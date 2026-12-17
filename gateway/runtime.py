"""One asyncio owner task holds both SDK contexts for each backend's lifetime."""

import asyncio
import hmac
import os
import secrets
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timedelta

from mcp import ClientSession, types
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from .adapters import gemini_course_list, uses_xuexitong
from .config import Store, UserError
from .course_link import CourseLink, TemporaryLink, WorkspaceLink
from .oauth import Grant
from .workspace import ApprovalWait, connection_tool, TOOLS, SHELL, STATUS, Workspace, draft_tool, settled
from .workspace import permissions as workspace_permissions
from .workspace import validate as workspace_validate

# The SDK copies this task context into its per-POST stateless server.
caller = ContextVar("caller")
transport_receive = ContextVar("transport_receive", default=None)


SERVER_VERSION = "1.7.0"


class GatewayServer(Server):
    """Keep the local name private when a service has a public alias."""

    def __init__(self, sid, public_id):
        super().__init__(sid, version=SERVER_VERSION)
        self.public_id = public_id

    def create_initialization_options(self, *args, **kwargs):
        options = super().create_initialization_options(*args, **kwargs)
        if caller.get((False, ""))[0]:
            options.server_name = self.public_id
        return options


def failure(text):
    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=text)])


class Backend:
    def __init__(self, hub, sid):
        self.hub = hub
        self.sid = sid
        self.spec = hub.store.settings.servers[sid]
        self.state = "stopped"
        self.error = ""
        self.tools = {}
        self.task = None
        self.workspace = Workspace(self) if self.spec.workspace else None
        self.mcp = self.session = self._grant = None
        self.local_token = secrets.token_urlsafe(32)
        self.serial = asyncio.Lock()
        self.change = asyncio.Lock()

    @property
    def grant(self):
        return self._grant

    @grant.setter
    def grant(self, value):
        if self.workspace and self._grant is not value:
            self.workspace.invalidate(public_only=True)
        self._grant = value

    def log(self, event):
        self.hub.log(self.sid, event)

    @property
    def public_id(self):
        return self.spec.public_id or self.sid

    def allowed(self):
        return [k for k in self.tools if k in self.spec.allowed_tools]

    def course_link_available(self):
        return bool(
            uses_xuexitong(self.sid, self.spec)
            and self.grant
            and self.state == "running"
            and self.spec.allowed_tools == self.allowed() == ["get_courses"]
        )

    def workspace_link_tools(self, *, draft=False, advanced=False, hybrid=False):
        if not self.workspace or not self.grant or self.grant.refresh or self.state != "running":
            return []
        names = [n for n in self.allowed() if n != "request_tests"]
        selected = workspace_permissions(names)
        draft_tools = [name for name in selected if name in ("read_text", "write_text", "edit_text")]
        required = list(WorkspaceLink.ADVANCED_TOOLS[:3])
        if hybrid:
            if advanced or draft or draft_tools != required:
                return []
            chosen = set(selected).union(WorkspaceLink.ADVANCED_TOOLS)
            if not chosen.intersection(WorkspaceLink.HYBRID_REQUESTS):
                chosen.discard("request_status")
            return [name for name in WorkspaceLink.HYBRID_TOOLS if name in chosen]
        if advanced:
            return list(WorkspaceLink.ADVANCED_TOOLS) if draft and draft_tools == required else []
        if draft:
            return draft_tools
        return selected

    def can_edit_adapter(self):
        return bool(
            (self.spec.sealed or self.spec.codex)
            and not self.grant
            and self.state == "running"
            and ("get_courses" in self.tools or self.spec.adapter == "xuexitong")
        )

    def info(self):
        link = self.grant and self.grant.course_link
        workspace_link = self.grant and self.grant.workspace_link
        return {
            "workspace_link_tools": self.workspace_link_tools(),
            "workspace_hybrid_link_tools": self.workspace_link_tools(hybrid=True),
            "workspace_link": workspace_link.info() if workspace_link else None,
            "workspace": self.workspace.info() if self.workspace else None,
            "course_link_available": self.course_link_available(),
            "adapter_editable": self.can_edit_adapter(),
            "adapter": "xuexitong" if uses_xuexitong(self.sid, self.spec) else "standard",
            "course_link": link.info() if link else None,
            "id": self.sid,
            "public_id": self.public_id,
            "title": self.spec.title or self.sid,
            "state": self.state,
            "error": self.error,
            "enabled": self.spec.enabled,
            "public": bool(self.grant),
            "imported": bool(self.spec.codex or self.spec.sealed or self.workspace),
            "origin": "json" if self.spec.sealed else "codex" if self.spec.codex else "config",
            "linked": bool(self.grant and self.grant.refresh),
            "allowed": self.spec.allowed_tools,
            "tools": [
                {"name": t.name, "description": (t.description or "")[:200]} for t in self.tools.values()
            ],
        }

    def check(self, public, token, *, discovery=False):
        if self.state != "running" or not token:
            return False
        if isinstance(token, WorkspaceLink):
            current = self.workspace_link_tools(
                draft=token.mode == "draft", advanced=token.advanced, hybrid=token.mode == "hybrid"
            )
            return bool(
                public
                and self.grant
                and self.grant.workspace_link is token
                and tuple(current) == token.tools
                and (discovery or token.active)
            )
        if public and isinstance(token, CourseLink):
            return (
                self.course_link_available()
                and token is self.grant.course_link
                and (discovery or token.active)
            )
        if public:
            return bool(self.grant and self.grant.accepts(token))
        return hmac.compare_digest(token.encode(), self.local_token.encode()) or self.full_access(public, token)

    def full_access(self, public, token):
        return bool(not public and self.workspace and SHELL in self.allowed() and self.workspace.access.accepts(token))

    def draft_check(self, token, name):
        expected = tuple(
            self.workspace_link_tools(
                draft=token.mode == "draft", advanced=token.advanced, hybrid=token.mode == "hybrid"
            )
        )
        valid = bool(
            token.mode in ("draft", "hybrid")
            and name in token.tools
            and token.tools == expected
            and self.check(True, token)
        )
        if not valid:
            token.discard_draft()
        return valid

    async def list_tools(self):
        public, token = caller.get()
        if not self.check(public, token, discovery=True):
            return []
        if isinstance(token, TemporaryLink):
            token.seen = True
            self.log("临时地址已读取工具清单")
        else:
            self.log("公网读取工具清单" if public else "本机读取工具清单")
        if self.full_access(public, token):
            shell = self.tools[SHELL].model_copy(deep=True)
            shell.description = (
                "本机完整访问。以当前 Windows 账户运行 PowerShell，无逐条确认，可操作工作区外文件和网络。"
                "在磁盘项目根目录执行，120 秒超时。用 request_status 查询并在完成后两分钟内领取一次输出，最多 32 KiB。"
            )
            return [shell, self.tools[STATUS]]
        names = token.tools if isinstance(token, WorkspaceLink) else self.allowed()
        if isinstance(token, WorkspaceLink) and token.mode == "draft":
            return [draft_tool(name, token.advanced) for name in names]
        if isinstance(token, WorkspaceLink):
            return [
                draft_tool(name, True) if token.mode == "hybrid" and name in WorkspaceLink.ADVANCED_TOOLS
                else connection_tool(self.tools[name], token.continuous)
                for name in names
            ]
        return [self.tools[k] for k in names]

    async def call(self, name, arguments):
        public, token = caller.get()
        if isinstance(token, WorkspaceLink) and (not self.check(public, token) or name not in token.tools):
            self.log("工作区临时地址拒绝调用")
            if token.mode in ("draft", "hybrid") and not token.active and self.check(public, token, discovery=True):
                return failure("本机尚未批准草稿访问。请先核对连接模式和工具清单，再允许本次临时链接。")
            return failure("请在本机核对工作区和工具清单，选择访问时长并确认后再试。临时连接只支持单独授权的后台测试申请。")
        if isinstance(token, CourseLink) and (
            not self.check(public, token) or name != "get_courses" or arguments
        ):
            self.log("临时地址拒绝调用")
            if not self.check(public, token, discovery=True):
                return failure("临时地址已失效，请在本机网关重新连接。")
            if not token.active:
                return failure(
                    "尚未获得本机授权。请在 Gemini 保存应用后，回到本机网关的学习通面板，"
                    "核对工具并点击「允许查询 1 小时」和「确认允许」，再重试。"
                )
            return failure("临时地址只允许无参数调用 get_courses。")
        # A queued request must never acquire a stronger grant retroactively.
        policy = self.workspace and (self.workspace.access.mode, self.workspace.access.session_id)
        async with self.serial:
            if self.workspace and policy != (self.workspace.access.mode, self.workspace.access.session_id):
                return failure("审核方式已变化，请核对后重新调用。")
            response = await self.dispatch(name, arguments, public, token)
        if not isinstance(response, ApprovalWait):
            return response
        # Waiting for the human or a background worker must not hold either request lock.
        try:
            response = await self.workspace.wait(response, public, token, transport_receive.get())
        except UserError as exc:
            return failure(str(exc))
        if not self.check(public, token) or name not in token.tools:
            return failure("调用权限已撤销。")
        self.log("工作区等待结束")
        return response

    async def dispatch(self, name, arguments, public, token):
        # Recheck after queueing: an admin may have revoked access in the meantime.
        draft_link = (
            token
            if isinstance(token, WorkspaceLink) and token.mode in ("draft", "hybrid")
            else None
        )
        permitted = draft_link.tools if draft_link else self.allowed()
        if self.full_access(public, token):
            permitted = (SHELL, STATUS)
        if not self.check(*caller.get()) or name not in permitted:
            self.log("拒绝未授权调用")
            return failure("该工具未获授权或服务已停止。")
        if draft_link and not self.draft_check(draft_link, name):
            return failure("草稿临时链接的工具或授权已变化，请重新连接。")
        try:
            if draft_link:
                versioned = draft_link.advanced or draft_link.mode == "hybrid"
                workspace_validate(
                    name,
                    arguments,
                    advanced=versioned and name in WorkspaceLink.ADVANCED_TOOLS,
                )
            elif self.workspace and isinstance(token, WorkspaceLink):
                workspace_validate(name, arguments)
            if self.workspace:
                result = await self.workspace.call(name, arguments, public, token)
            else:
                result = await self.session.call_tool(
                    name, arguments, read_timeout_seconds=timedelta(seconds=120)
                )
        except UserError as exc:
            self.log("工作区操作未完成")
            if draft_link and not self.draft_check(draft_link, name):
                return failure("草稿临时链接的工具或授权已变化，请重新连接。")
            return failure(str(exc))
        except Exception:  # noqa: BLE001 - never echo backend exceptions to callers
            self.log("后端调用中断")
            return failure("调用中断，请检查服务状态。")
        current = draft_link.tools if draft_link else self.allowed()
        if not self.check(*caller.get()) or name not in current:
            if draft_link:
                draft_link.discard_draft()
            return failure("调用权限已撤销。")
        if draft_link and not self.draft_check(draft_link, name):
            return failure("草稿临时链接的工具或授权已变化，请重新连接。")
        if isinstance(result, ApprovalWait):
            return result
        self.log("工具返回错误" if result.isError else "工具调用完成")
        if result.isError and uses_xuexitong(self.sid, self.spec) and arguments.get("cursor"):
            return failure("续查失败，游标可能已经失效，请去掉 cursor 重新查询。")
        if public and uses_xuexitong(self.sid, self.spec) and name == "get_courses":
            return gemini_course_list(result)
        return result

    async def discover(self, session):
        tools, cursor = {}, None
        for _ in range(100):
            page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                if tool.name in tools:
                    raise UserError("后端返回了重名工具。")
                tools[tool.name] = tool
            cursor = page.nextCursor
            if not cursor:
                return tools
        raise UserError("后端的工具清单超过分页上限。")

    async def run(self):
        try:
            server = GatewayServer(self.sid, self.public_id)
            server.list_tools()(self.list_tools)
            # Backend validates its own inputs. The live allowlist takes priority over the SDK cache.
            server.call_tool(validate_input=False)(self.call)
            manager = StreamableHTTPSessionManager(
                server, stateless=True, json_response=True, max_request_body_size=1024 * 1024
            )
            if self.workspace:
                await asyncio.to_thread(self.workspace.journal.load)
                async with manager.run():
                    self.tools, self.mcp = TOOLS, manager
                    self.state = "running"
                    self.log("工作区已启动")
                    self.ready.set()
                    await self.exit.wait()
                return
            params = self.hub.store.params(self.spec)
            with open(os.devnull, "w") as sink:  # noqa: ASYNC230 - platform null device for child stderr
                async with (
                    stdio_client(params, errlog=sink) as streams,
                    ClientSession(*streams) as session,
                    manager.run(),
                ):
                    await session.initialize()
                    self.tools = await self.discover(session)
                    self.session, self.mcp = session, manager
                    self.state = "running"
                    self.log("服务已启动")
                    self.ready.set()
                    while not self.exit.is_set():
                        try:
                            await asyncio.wait_for(self.exit.wait(), 15)
                        except TimeoutError:
                            # Detect a child that exited without a final message. No automatic replay.
                            if not self.serial.locked():
                                async with asyncio.timeout(10):
                                    await session.send_ping()
        except UserError as exc:
            self.error = str(exc)
        except Exception:  # noqa: BLE001 - isolate failed stdio processes and SDK task groups
            self.error = "服务连接失败，请检查启动程序、参数和工作目录。"
        finally:
            if self.workspace:
                self.workspace.invalidate()
                if self.workspace.job:
                    await asyncio.shield(self.workspace.job.task)
            self.session = self.mcp = self.grant = None
            self.hub.release_tunnel()
            self.state = "error" if self.error else "stopped"
            self.ready.set()
            self.log("服务连接失败" if self.error else "服务已停止")

    async def start(self):
        if self.task and not self.task.done():
            return
        self.error, self.state = "", "starting"
        self.exit, self.ready = asyncio.Event(), asyncio.Event()
        self.task = asyncio.create_task(self.run(), name=self.sid)
        try:
            await asyncio.wait_for(self.ready.wait(), 35)
        except TimeoutError:
            self.error = "启动超时，请检查后端程序。"
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.error:
            raise UserError(self.error)

    async def stop(self):
        self.grant = None
        self.hub.release_tunnel()
        if self.task and not self.task.done():
            starting = self.state == "starting"
            self.state = "stopping"
            self.exit.set()
            if starting:
                self.task.cancel()
            done, _ = await asyncio.wait([self.task], timeout=6)
            if not done:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        self.error, self.state = "", "stopped"

    def permissions(self, names):
        if not isinstance(names, list) or not all(isinstance(n, str) and n in self.tools for n in names):
            raise UserError("工具清单已变动，请刷新。")
        old = self.spec.allowed_tools
        self.spec.allowed_tools = (
            workspace_permissions(names) if self.workspace else list(dict.fromkeys(names))
        )
        try:
            self.hub.store.save()
        except OSError:
            self.spec.allowed_tools = old
            raise
        self.grant = None
        self.hub.release_tunnel()
        if self.workspace:
            self.workspace.invalidate()
        self.log("工具授权已更新")

    def open_route(self, data):
        if not self.hub.base or not self.allowed() or data.get("confirm") != self.allowed():
            raise UserError("请核对公网地址和工具清单后重试。")
        self.grant = Grant(self.hub.base, self.public_id, self.allowed())
        self.log("已开启公网路由")

    def draft_link(self, nonce):
        if not isinstance(nonce, str):
            raise UserError("请选择本次草稿链接。")
        link = self.grant and self.grant.workspace_link
        if not link or link.nonce != nonce or link.mode not in ("draft", "hybrid") or not self.check(True, link):
            raise UserError("草稿链接已变化或已失效，请重新打开预览。")
        return link

    async def draft_preview(self, nonce):
        link = self.draft_link(nonce)
        async with self.serial:
            async with self.change:
                if self.hub.backends.get(self.sid) is not self:
                    raise UserError("服务已移除，请刷新。")
                link = self.draft_link(nonce)
                result = await self.workspace.draft_preview(link)
                self.draft_link(nonce)
                return result

    async def draft_apply(self, data):
        if set(data) != {"id", "nonce", "confirm"}:
            raise UserError("整组应用只接受本次工作区、链接和预览确认。")
        link = self.draft_link(data.get("nonce"))
        review = self.workspace.take_draft_review(link, data.get("confirm"))
        async with self.serial:
            async with self.change:
                if self.hub.backends.get(self.sid) is not self:
                    raise UserError("服务已移除，请刷新。")
                link = self.draft_link(data["nonce"])
                if self.workspace.job:
                    raise UserError("请先停止运行中的测试或终端命令。")
                self.workspace.check_draft_review(link, review)
                current = await asyncio.to_thread(review["draft"].changes)
                if current != review["changes"]:
                    raise UserError("草稿内容与预览不一致，请重新预览。")
                self.draft_link(data["nonce"])
                self.workspace.check_draft_review(link, review)
                def clear_committed(_):
                    if link.draft is review["draft"]:
                        if link.advanced or link.mode == "hybrid":
                            link.revision += 1
                        link.discard_draft()

                committed = await settled(
                    self.workspace.journal.commit_draft, review["changes"], on_success=clear_committed
                )
                count = len(review["changes"])
                self.log(f"已应用整组草稿，写入 {count} 个文件")
                return {"count": count, "request_id": committed["id"]}

    async def recovery_preview(self, data):
        if set(data) != {"id"}:
            raise UserError("恢复预览只接受当前工作区标识。")
        async with self.serial:
            async with self.change:
                if self.hub.backends.get(self.sid) is not self:
                    raise UserError("服务已移除，请刷新。")
                return await self.workspace.recovery_preview()

    async def recovery_apply(self, data):
        if set(data) != {"id", "confirm"}:
            raise UserError("恢复确认只接受当前工作区和预览确认。")
        review = self.workspace.take_recovery_review(data.get("confirm"))
        async with self.serial:
            async with self.change:
                if self.hub.backends.get(self.sid) is not self:
                    raise UserError("服务已移除，请刷新。")
                if self.workspace.job:
                    raise UserError("请先停止运行中的测试或终端命令。")
                self.workspace.check_recovery_review(review)
                await self.workspace.check_recovery_scope(review)
                result = await settled(self.workspace.journal.recover, review["files"])
                count = len(result["recovered"])
                self.log(f"已处理中断恢复，本次恢复 {count} 个文件")
                return {"count": count}

    async def action(self, op, data):
        if op == "draft-preview" and self.workspace:
            return await self.draft_preview(data.get("nonce"))
        if op == "draft-apply" and self.workspace:
            return await self.draft_apply(data)
        if op == "recovery-preview" and self.workspace:
            return await self.recovery_preview(data)
        if op == "recovery-apply" and self.workspace:
            return await self.recovery_apply(data)
        async with self.change:
            if self.hub.backends.get(self.sid) is not self:
                raise UserError("服务已移除，请刷新。")
            if op == "autostart":
                if type(data.get("enabled")) is not bool:
                    raise UserError("缺少启动设置。")
                previous = self.spec.enabled
                self.spec.enabled = data["enabled"]
                try:
                    self.hub.store.save()
                except OSError:
                    self.spec.enabled = previous
                    raise
                self.log("已更新随网关启动设置")
            elif op == "stop":
                await self.stop()
            elif op in ("start", "restart"):
                if op == "restart":
                    await self.stop()
                await self.start()
            elif op == "private":
                self.grant = None
                self.hub.release_tunnel()
                self.log("已撤销公网授权")
            elif op == "rotate":
                if self.workspace:
                    self.workspace.invalidate()
                self.local_token = secrets.token_urlsafe(32)
                self.log("已更换本机密钥")
            elif (
                op == "remove"
                and (self.spec.codex or self.spec.sealed or self.workspace)
                and self.state in ("stopped", "error")
            ):
                if self.workspace:
                    journal = self.workspace.journal
                    try:
                        journal.load_if_present()
                    except Exception:
                        raise UserError("无法读取加密历史，不能确认是否存在未决恢复；未移除工作区。") from None
                    if journal.recovery:
                        raise UserError("存在未完成的修改，加密恢复依据仍需保留；未移除工作区。")
                del self.hub.store.settings.servers[self.sid]
                try:
                    self.hub.store.save()
                except OSError:
                    self.hub.store.settings.servers[self.sid] = self.spec
                    raise
                del self.hub.backends[self.sid]
                if self.workspace:
                    self.workspace.journal.path.unlink(missing_ok=True)
                self.log("已移除导入服务")
            elif self.state != "running" and not (self.workspace and op == "history-preview"):
                raise UserError("请先启动服务。")
            elif self.workspace and op in ("command-list", "command-detail", "command-clear"):
                commands = self.workspace.commands
                if op == "command-list":
                    return {"revision": commands.revision, "rows": commands.rows()}
                if op == "command-detail":
                    return commands.detail(data.get("request_id"))
                if type(data.get("revision")) is not int or data["revision"] != commands.revision:
                    raise UserError("指令记录已更新，请刷新后重试。")
                commands.clear()
                return {}
            elif self.workspace and op in ("full-review", "full-start", "full-stop", "review-mode"):
                return self.workspace.access.action(op, data)
            elif self.workspace and op in ("cancel-test-job", "cancel-shell"):
                job = self.workspace.job
                if not job or (job.command is not None) != (op == "cancel-shell"):
                    raise UserError("当前没有该类型的运行中任务。")
                return await job.stop(data.get("request_id"))
            elif self.workspace and op in ("attach-logs", "detach-logs"):
                return await self.workspace.set_logs(op, data)
            elif self.workspace and op in ("review", "approve", "approve-image", "approve-shell", "reject", "history-preview", "undo"):
                try:
                    return await self.workspace.admin(op, data)
                except UserError:
                    raise
                except Exception:  # noqa: BLE001 - keep private paths and Windows errors off the wire
                    raise UserError("操作失败，请检查文件是否被占用、目录是否可写。") from None
                finally:
                    self.workspace.notify(data.get("request_id"))
            elif op == "adapter":
                adapter = data.get("adapter")
                if not self.can_edit_adapter() or adapter not in ("standard", "xuexitong"):
                    raise UserError("请先关闭公网访问，并核对当前服务是否支持学习通模式。")
                previous = self.spec.adapter
                self.spec.adapter = adapter
                try:
                    self.hub.store.save()
                except OSError:
                    self.spec.adapter = previous
                    raise
                self.log("已启用学习通模式" if adapter == "xuexitong" else "已恢复标准模式")
            elif op == "draft-preview" and self.workspace:
                return await self.draft_preview(data.get("nonce"))
            elif op == "tools":
                self.permissions(data.get("allowed"))
            elif op == "key":
                return {"value": self.local_token}
            elif op == "connect" and self.hub.tunnel:
                await self.hub.tunnel.connect(self, data)
            elif op == "public":
                if self.hub.tunnel and (self.hub.tunnel.lock.locked() or self.hub.tunnel.mode != "idle"):
                    raise UserError("自动转发正在使用，请通过面板连接。")
                self.open_route(data)
            elif op == "workspace-link" and self.workspace_link_tools():
                mode = data.get("mode", "standard")
                advanced = data.get("advanced", False)
                if mode not in ("standard", "draft", "hybrid"):
                    raise UserError("工作区临时地址模式无效。")
                if type(advanced) is not bool or (advanced and mode != "draft"):
                    raise UserError("批量草稿参数无效。")
                tools = self.workspace_link_tools(
                    draft=mode == "draft", advanced=advanced, hybrid=mode == "hybrid"
                )
                if (advanced or mode == "hybrid") and not tools:
                    raise UserError("统一或批量草稿需要 read_text、write_text 和 edit_text 全部授权。")
                if data.get("confirm") != tools or self.grant.session_link:
                    raise UserError("请核对工作区工具并先撤销已有的临时地址。")
                key = secrets.token_urlsafe(32)
                link = WorkspaceLink(key, tools, mode, advanced, continuous=data.get("continuous", False))
                self.grant.workspace_link = link
                self.log("已生成工作区临时地址，等待本机确认")
                return {"value": f"{self.hub.base}/session/{key}", "nonce": link.nonce}
            elif op in ("workspace-approve", "workspace-revoke") and self.workspace and self.grant:
                link = self.grant.workspace_link
                if not link or link.nonce != data.get("nonce"):
                    raise UserError("工作区临时地址已变更或过期，请刷新。")
                if op == "workspace-approve":
                    advanced = data.get("advanced", False)
                    if (
                        type(advanced) is not bool
                        or advanced != link.advanced
                        or data.get("mode", "standard") != link.mode
                        or data.get("confirm") != list(link.tools)
                        or not self.check(True, link, discovery=True)
                    ):
                        raise UserError("请重新核对工作区工具和草稿模式。")
                    duration = data.get("duration", WorkspaceLink.DEFAULT_MINUTES)
                    if "full_confirm" in data or "acknowledge" in data:
                        self.workspace.access.activate(data.get("full_confirm"), data.get("acknowledge"),
                                                       approving=link, duration=duration)
                    else:
                        link.approve(duration)
                    validity = "直到服务停止" if link.expires is None else f"{duration} 分钟后失效"
                    self.log(f"已允许临时访问工作区，{validity}")
                else:
                    link.discard_draft()
                    self.grant.workspace_link = None
                    self.workspace.prune()
                    self.log("已撤销工作区临时地址")
            elif op == "course-link" and self.course_link_available():
                if data.get("confirm") != ["get_courses"] or self.grant.course_link:
                    raise UserError("请核对课程权限并先撤销已有的临时地址。")
                key = secrets.token_urlsafe(32)
                self.grant.course_link = CourseLink(key)
                self.log("已生成临时地址，等待本机确认")
                return {"value": f"{self.hub.base}/session/{key}", "nonce": self.grant.course_link.nonce}
            elif op in ("course-approve", "course-revoke") and self.course_link_available():
                link = self.grant.course_link
                if not link or link.nonce != data.get("nonce"):
                    raise UserError("临时地址已变更或过期，请刷新。")
                if op == "course-approve":
                    link.approve()
                    self.log("临时地址已允许查询课程，1 小时后失效")
                else:
                    self.grant.course_link = None
                    self.log("已撤销临时地址")
            elif op == "manual-id" and self.grant and not self.grant.refresh:
                return {"value": self.grant.manual_id()}
            elif op == "manual-secret" and self.grant and not self.grant.refresh:
                secret = self.grant.manual_secret(data.get("client_id"))
                if not secret:
                    raise UserError("客户端已过期或路由已更换，请重新复制 ID 和密码。")
                return {"value": secret}
            elif op == "pair" and self.grant:
                return {"value": self.grant.pair()}
            else:
                raise UserError("操作不可用，请刷新。")
            return {}


class Hub:
    def __init__(self, store: Store, base=None):
        self.store, self.base = store, base
        self.tunnel = None
        self.tray = None
        self.events = deque(maxlen=100)
        self.backends = {sid: Backend(self, sid) for sid in store.settings.servers}
        self.shutdown = asyncio.Event()
        self.admin_token = secrets.token_urlsafe(32)

    def log(self, sid, event):
        self.events.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "id": sid, "event": event})

    def release_tunnel(self):
        if self.tunnel:
            self.tunnel.release_if_unused()

    def update_tray(self):
        if self.tray:
            self.tray.set_access(any(b.workspace and b.workspace.access.session_id for b in self.backends.values()))

    def emergency_stop(self):
        for b in self.backends.values():
            if b.workspace:
                b.workspace.invalidate()
        self.disconnect_all()
        self.log("gateway", "紧急停止已撤销公网及完整访问，清空申请并停止工作区任务")

    def disconnect_all(self):
        if self.tunnel:
            self.tunnel.disconnect()
        else:
            for backend in self.backends.values():
                backend.grant = None

    async def close(self):
        self.disconnect_all()
        await asyncio.gather(*(b.stop() for b in self.backends.values()))
