"""First-party workspace tool provider. MCP submits proposals, local admins decide."""

import asyncio
import json
import secrets
import subprocess
from datetime import datetime
from pathlib import Path
from time import monotonic, time

from mcp import types

from ..config import Folder, Service, UserError
from ..course_link import WorkspaceLink
from .desktop import TASK, run_tests
from .draft import Draft
from .history import GROUP_OPS, Journal, diff, proposal, record, summary
from .storage import LIMIT, Tree

READ = {
    "list_directory": "列出目录中的项目，根目录用 . 表示。",
    "read_text": "读取 UTF-8 文本，单文件最多 256 KiB。",
    "search_text": "在目录内递归搜索文本，返回匹配的相对路径、行号和片段。",
    "stat_path": "查看相对路径的文件类型与字节数。",
}
REQUESTS = {
    "write_text": "新建或覆盖 UTF-8 文本文件。",
    "edit_text": "替换文件中唯一匹配的一段原文。",
    "make_directory": "在已有目录内新建一级文件夹。",
    "copy_file": "复制文本文件到新路径。",
    "move_file": "把文本文件移到新路径。",
    "trash_file": "移除文本文件，可在本机最近 20 条历史里恢复。",
    "request_tests": "运行本机预设的 Python unittest 测试，仅返回退出码。",
}
STATUS = "request_status"
FIELDS = {
    "search_text": ["query"],
    "write_text": ["text"],
    "edit_text": ["find", "replacement"],
    "move_file": ["destination"],
    "copy_file": ["destination"],
    STATUS: ["request_id"],
}


def definition(name, description):
    keys = FIELDS.get(name, [])
    required = list(keys)
    if name not in (STATUS, "request_tests"):
        keys = ["path", *keys]
        if name not in ("list_directory", "search_text"):
            required.append("path")
    fields = {}
    for key in keys:
        fields[key] = {
            "type": "string",
            "maxLength": LIMIT if key in ("find", "text", "replacement") else 2048,
        }
        if key not in ("text", "replacement"):
            fields[key]["minLength"] = 1
        if key in ("path", "destination"):
            fields[key]["description"] = "工作区内的相对路径，使用 / 分隔。"
    if name in REQUESTS:
        description += " 仅提交申请，等待用户在本机批准。请使用 request_status 查询结果。"
    return types.Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": fields,
            "required": required,
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            readOnlyHint=name not in REQUESTS,
            openWorldHint=name == "request_tests",
            destructiveHint=name in REQUESTS,
        ),
    )


TOOLS = {
    n: definition(n, d)
    for n, d in {**READ, STATUS: "用 request_id 查询本次申请的处理结果。", **REQUESTS}.items()
}


def draft_tool(name, advanced=False):
    purposes = {
        "read_text": "读取 UTF-8 文本，单文件最多 256 KiB。",
        "write_text": "新建或覆盖 UTF-8 文本，单文件最多 256 KiB。",
        "edit_text": "替换 UTF-8 文本中唯一匹配的一段原文，结果文本最多 256 KiB。",
    }
    note = " 修改只存于本次链接的内存草稿，未写回磁盘，成功后可以直接回读并继续编辑。"
    if name in purposes:
        tool = TOOLS[name].model_copy(update={"description": purposes[name] + note}, deep=True)
        if advanced and name in ("write_text", "edit_text"):
            tool.description += (
                " 先调用 draft_status 获取 revision，并填写 expected_revision；"
                "成功后改用返回的新 revision，版本不符时先查询，不要重放旧请求。"
            )
            tool.inputSchema["properties"]["expected_revision"] = {
                "type": "integer",
                "minimum": 0,
                "description": "draft_status 返回的当前草稿版本。",
            }
            tool.inputSchema["required"].append("expected_revision")
        return tool
    if name == "draft_status" and advanced:
        return types.Tool(
            name=name,
            description=(
                "查询本次批量草稿的真实差异、revision 和文件计数，无参数。"
                "中断后先调用本工具，再按需用 read_text 回读；不返回正文。"
            ),
            inputSchema={
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, openWorldHint=False
            ),
        )
    if name == "draft_batch" and advanced:
        path = {
            "type": "string",
            "minLength": 1,
            "maxLength": 2048,
            "description": "工作区内的相对路径，使用 / 分隔。",
        }
        edit = {
            "type": "object",
            "properties": {
                "op": {"type": "string", "const": "edit_text"},
                "path": path,
                "find": {"type": "string", "minLength": 1, "maxLength": LIMIT},
                "replacement": {"type": "string", "maxLength": LIMIT},
            },
            "required": ["op", "path", "find", "replacement"],
            "additionalProperties": False,
        }
        write = {
            "type": "object",
            "properties": {
                "op": {"type": "string", "const": "write_text"},
                "path": path,
                "text": {"type": "string", "maxLength": LIMIT},
            },
            "required": ["op", "path", "text"],
            "additionalProperties": False,
        }
        return types.Tool(
            name=name,
            description=(
                "按顺序执行 1 至 16 项 edit_text/write_text，全部成功后一次发布到当前内存草稿。"
                "先调用 draft_status 并填写 expected_revision；任何失败或版本不符均不改动原草稿。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "operations": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 16,
                        "items": {"oneOf": [edit, write]},
                    },
                },
                "required": ["expected_revision", "operations"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(
                readOnlyHint=False, destructiveHint=True, openWorldHint=False
            ),
        )
    raise UserError("该工具不是高级草稿工具。")


def inspect_folder(raw):
    with Tree(raw) as tree:
        return Folder(path=str(tree.root), identity=tree.identity)


def add_folder(store, folder, title):
    if not isinstance(title, str) or len(title.strip()) > 64 or not title.isprintable():
        raise UserError("请填写不超过 64 个字符的名称。")
    path = Path(folder.path)
    for s in store.settings.servers.values():
        if s.workspace:
            other = Path(s.workspace.path)
            if (
                s.workspace.identity == folder.identity
                or other.is_relative_to(path)
                or path.is_relative_to(other)
            ):
                raise UserError("该目录与现有工作区重叠，请另选独立目录。")
    sid = "ws-" + secrets.token_hex(5)
    return store.insert(
        sid,
        Service(
            workspace=folder, adapter="standard", title=title.strip() or path.name, allowed_tools=list(READ)
        ),
    )


def permissions(names):
    # Polling belongs to the request tools, never to an unrelated read permission.
    selected = set(names)
    if selected.intersection(REQUESTS):
        selected.add(STATUS)
    else:
        selected.discard(STATUS)
    return [key for key in TOOLS if key in selected]


def validate(name, args, *, advanced=False):
    if advanced:
        return validate_advanced(name, args)
    schema = TOOLS[name].inputSchema
    if (
        not isinstance(args, dict)
        or not set(schema["required"]) <= args.keys() <= schema["properties"].keys()
    ):
        raise UserError("请核对工具参数。")
    for k, v in args.items():
        spec = schema["properties"][k]
        if not isinstance(v, str) or not spec.get("minLength", 0) <= len(v) <= spec["maxLength"]:
            raise UserError("请核对参数类型和长度。")


def validate_advanced(name, args):
    if name == "read_text":
        return validate(name, args)
    if name in ("write_text", "edit_text"):
        fields = set(TOOLS[name].inputSchema["properties"])
        if not isinstance(args, dict) or set(args) != fields | {"expected_revision"}:
            raise UserError("高级文本修改必须只包含原参数和 expected_revision。")
        if type(args["expected_revision"]) is not int or args["expected_revision"] < 0:
            raise UserError("expected_revision 必须是非负整数。")
        return validate(name, {key: value for key, value in args.items() if key != "expected_revision"})
    if name == "draft_status":
        if args != {}:
            raise UserError("draft_status 不接受参数。")
        return
    if name != "draft_batch" or not isinstance(args, dict):
        raise UserError("请核对高级草稿工具参数。")
    if set(args) != {"expected_revision", "operations"}:
        raise UserError("draft_batch 只接受 expected_revision 和 operations。")
    if type(args["expected_revision"]) is not int or args["expected_revision"] < 0:
        raise UserError("expected_revision 必须是非负整数。")
    operations = args["operations"]
    if not isinstance(operations, list) or not 1 <= len(operations) <= 16:
        raise UserError("每批必须包含 1 至 16 项操作。")
    for item in operations:
        if not isinstance(item, dict) or item.get("op") not in ("edit_text", "write_text"):
            raise UserError("每项操作只支持 edit_text 或 write_text。")
        name = item["op"]
        fields = {"op", "path", *(FIELDS[name])}
        if set(item) != fields:
            raise UserError("批量操作字段与 op 不匹配。")
        validate(name, {key: value for key, value in item.items() if key != "op"})


def result(data):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]
    )


async def settled(func, *args, on_success=None):
    """Keep the caller's locks until a worker and its required cleanup have settled."""
    work = asyncio.create_task(asyncio.to_thread(func, *args))
    cancelled = None
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError as exc:
            cancelled = exc
    value = work.result()
    if on_success:
        on_success(value)
    if cancelled:
        raise cancelled
    return value


def run_check(journal):
    with journal.tree() as tree:
        tree.locate("tests", folder=True)
        return run_tests(tree.root)


class Workspace:
    def __init__(self, backend):
        self.backend = backend
        self.journal = Journal(backend.hub.store.path, backend.sid, backend.spec.workspace)
        self.pending = {}
        self.results = {}
        self.reviews = {}
        self.draft_reviews = {}
        self.recovery_reviews = {}
        self.epoch = 0

    def invalidate(self, public_only=False):
        self.epoch += 1
        for key, item in list(self.pending.items()):
            if not public_only or item["public"]:
                del self.pending[key]
        self.reviews.clear()
        self.draft_reviews.clear()
        if not public_only:
            self.recovery_reviews.clear()
        for key, item in list(self.results.items()):
            if not public_only or item["public"]:
                del self.results[key]

    def prune(self):
        for key, item in list(self.pending.items()):
            if time() >= item["expires"] or not self.backend.check(item["public"], item["token"]):
                del self.pending[key]
        for key, (_, expiry) in list(self.reviews.items()):
            if monotonic() >= expiry:
                del self.reviews[key]
        for key, item in list(self.draft_reviews.items()):
            if monotonic() >= item["expires"]:
                del self.draft_reviews[key]
        for key, item in list(self.recovery_reviews.items()):
            if monotonic() >= item["expires"]:
                del self.recovery_reviews[key]

    def recovery_info(self):
        journal = self.journal
        if self.backend.state in ("stopped", "error") and not journal.loaded and not journal.load_failed:
            try:
                journal.load_if_present()
            except Exception:
                pass
        if journal.load_failed:
            return {"active": False, "count": 0, "unreadable": True}
        count = 0
        if journal.recovery:
            count = sum(
                item.get("state") not in ("planned", "restored")
                for item in journal.recovery.get("progress", {}).values()
            )
        return {"active": bool(journal.recovery), "count": count, "unreadable": False}

    def require_journal(self):
        if not self.journal.loaded and not self.journal.load_failed:
            try:
                self.journal.load_if_present()
            except Exception:
                pass
        if self.journal.load_failed:
            raise UserError("加密历史无法读取，请先恢复可读取状态；未执行修改。")

    def info(self):
        self.prune()
        recovery = self.recovery_info()
        return {
            "path": self.journal.spec.path,
            "pending": [
                {**summary(item["change"]), "expires": item["expires"], "public": item["public"]}
                for item in self.pending.values()
            ],
            "history": [summary(c) for c in self.journal.entries],
            "recovery": recovery,
            "write_tools": [k for k in REQUESTS if k != "request_tests"],
        }

    def prepare(self, name, args):
        with self.journal.tree() as tree:
            if name in READ:
                return tree.query(name, args)
            before, after = proposal(tree, name, args)
            return record(name, before, after, args["path"] if name == "copy_file" else None)

    async def draft_preview(self, link):
        if link.mode not in ("draft", "hybrid") or not link.active:
            raise UserError("当前链接没有可预览的活动草稿。")
        if self.journal.recovery:
            raise UserError("上次修改未完成，请先处理恢复，再预览新的草稿。")
        changes = await asyncio.to_thread(link.draft.changes) if link.draft else {}
        if not self.backend.check(True, link) or self.backend.grant.workspace_link is not link:
            raise UserError("草稿授权已变化，请重新打开预览。")
        files = []
        for path, change in changes.items():
            before = {path: change["before"]}
            after = {path: change["after"]}
            files.append({
                "path": path,
                "kind": "created" if change["before"] is None else "modified",
                "before": change["before"],
                "after": change["after"],
                "diff": diff(before, after),
            })
        result = {"nonce": link.nonce, "count": len(files), "files": files}
        if files:
            ticket = secrets.token_urlsafe(24)
            self.draft_reviews[ticket] = {
                "op": "draft-apply",
                "link": link,
                "draft": link.draft,
                "revision": link.draft.revision,
                "changes": changes,
                "expires": monotonic() + 180,
            }
            result["confirm"] = ticket
        return result

    def take_draft_review(self, link, ticket):
        self.prune()
        review = isinstance(ticket, str) and self.draft_reviews.get(ticket)
        if not review or review["link"] is not link or review["draft"] is not link.draft:
            raise UserError("确认已失效，请重新预览当前草稿。")
        self.check_draft_review(link, review)
        del self.draft_reviews[ticket]
        return review

    def check_draft_review(self, link, review):
        if (
            review["op"] != "draft-apply"
            or monotonic() >= review["expires"]
            or review["link"] is not link
            or review["draft"] is not link.draft
            or review["draft"].revision != review["revision"]
        ):
            raise UserError("草稿已变化或确认已过期，请重新预览。")

    async def recovery_preview(self):
        self.require_journal()
        result = await asyncio.to_thread(self.journal.recovery_preview)
        revision = result.pop("revision")
        if revision != self.journal.recovery_fingerprint():
            raise UserError("恢复记录已变化，请重新预览。")
        if self.journal.recovery:
            ticket = secrets.token_urlsafe(24)
            self.recovery_reviews[ticket] = {
                "op": "recovery-apply",
                "recovery": self.journal.recovery,
                "revision": revision,
                "generation": self.journal.recovery_revision,
                "files": [dict(item) for item in result["files"]],
                "expires": monotonic() + 180,
            }
            result["confirm"] = ticket
        return result

    def take_recovery_review(self, ticket):
        self.prune()
        review = isinstance(ticket, str) and self.recovery_reviews.get(ticket)
        if not review:
            raise UserError("恢复确认已失效，请重新预览。")
        del self.recovery_reviews[ticket]
        self.check_recovery_review(review)
        return review

    def check_recovery_review(self, review):
        if (
            review["op"] != "recovery-apply"
            or monotonic() >= review["expires"]
            or review["recovery"] is not self.journal.recovery
            or review["revision"] != self.journal.recovery_fingerprint()
            or review["generation"] != self.journal.recovery_revision
        ):
            raise UserError("恢复记录或进度已变化，请重新预览。")

    async def check_recovery_scope(self, review):
        self.check_recovery_review(review)
        current = await asyncio.to_thread(self.journal.recovery_preview)
        self.check_recovery_review(review)
        approved = {item["path"]: item["action"] for item in review["files"]}
        actual = {item["path"]: item["action"] for item in current["files"]}
        if actual != approved:
            raise UserError("恢复路径或动作已变化，请重新预览后再确认。")

    def require_draft_revision(self, link, expected):
        if type(expected) is not int or expected < 0 or expected != link.revision:
            raise UserError("草稿版本已变化，请先调用 draft_status 获取最新 revision，再重新提交。")

    def publish_draft(self, link, public, base, candidate, expected):
        if not self.backend.check(public, link) or self.backend.grant.workspace_link is not link:
            raise UserError("调用权限已撤销。")
        self.require_draft_revision(link, expected)
        if link.draft is not base:
            raise UserError("草稿已变化，请先调用 draft_status 获取最新 revision，再重新提交。")
        link.draft = candidate
        link.revision += 1
        return len(candidate._entries)

    async def call(self, name, args, public, token):
        if (name in REQUESTS or name == "draft_batch") and self.journal.recovery:
            raise UserError("上次修改未完成，请先在本机处理恢复，再提交新的修改。")
        if (
            isinstance(token, WorkspaceLink)
            and token.mode in ("draft", "hybrid")
            and (token.mode == "draft" or name in WorkspaceLink.ADVANCED_TOOLS)
        ):
            if not token.active or not token.tools or name not in token.tools:
                raise UserError("请先在本机批准这个草稿临时链接，未批准时不可操作。")
            versioned = token.advanced or token.mode == "hybrid"
            validate(name, args, advanced=versioned)
            if name == "draft_status":
                changes = await asyncio.to_thread(token.draft.changes) if token.draft else {}
                if not self.backend.check(public, token):
                    token.discard_draft()
                    raise UserError("调用权限已撤销。")
                files = [
                    {
                        "path": path,
                        "kind": "created" if change["before"] is None else "modified",
                    }
                    for path, change in changes.items()
                ]
                return result(
                    {
                        "revision": token.revision,
                        "changed_files": len(files),
                        "files": files,
                    }
                )
            draft = token.draft
            if name == "read_text":
                if draft is None:
                    draft = token.draft = Draft(self.backend.spec.workspace)
                text = await asyncio.to_thread(draft.read_text, args["path"])
                if not self.backend.check(public, token):
                    token.discard_draft()
                    raise UserError("调用权限已撤销。")
                return result({"text": text})
            if name not in ("write_text", "edit_text", "draft_batch"):
                raise UserError("草稿临时链接只允许已授权的文本读取、状态查询、写入或替换。")
            if versioned:
                expected = args["expected_revision"]
                self.require_draft_revision(token, expected)
                base = token.draft
                candidate = base.fork() if base else Draft(self.backend.spec.workspace)
                if name == "draft_batch":
                    await settled(candidate.apply_batch, args["operations"])
                else:
                    values = [args["path"], *(args[key] for key in FIELDS[name])]
                    await settled(getattr(candidate, name), *values)
                await settled(candidate.changes)
                changed = self.publish_draft(token, public, base, candidate, expected)
                data = {
                    "status": "drafted",
                    "revision": token.revision,
                    "changed_files": changed,
                }
                if name == "draft_batch":
                    data["operations"] = len(args["operations"])
                else:
                    data["message"] = (
                        "修改已保存到本次临时链接的内存草稿，未写回磁盘，也不会产生逐条审批或文件历史。"
                    )
                return result(data)
            if name not in ("write_text", "edit_text"):
                raise UserError("草稿临时链接只允许已授权的文本读取、写入或替换。")
            if draft is None:
                draft = token.draft = Draft(self.backend.spec.workspace)
            values = [args["path"], *(args[key] for key in FIELDS[name])]
            await asyncio.to_thread(getattr(draft, name), *values)
            if not self.backend.check(public, token):
                token.discard_draft()
                raise UserError("调用权限已撤销。")
            return result(
                {
                    "status": "drafted",
                    "message": "修改已保存到本次临时链接的内存草稿，未写回磁盘，也不会产生逐条审批或文件历史。",
                }
            )
        validate(name, args)
        self.prune()
        if name == STATUS:
            key = args["request_id"]
            item = self.pending.get(key) or self.results.get(key)
            if not item or (item["public"], item["token"]) != (public, token):
                raise UserError("找不到申请，可能已过期或权限已变更。")
            if "result" in item:
                return result(item["result"])
            return result({"status": "pending", "expires": item["expires"]})
        if name in REQUESTS and len(self.pending) >= 8:
            raise UserError("待审批队列已满，请先在本机处理。")
        epoch = self.epoch
        data = await asyncio.to_thread(self.prepare, name, args)
        if name in READ:
            return result(data)
        if epoch != self.epoch or not self.backend.check(public, token) or name not in self.backend.allowed():
            raise UserError("权限已撤销。")
        key = data["id"]
        expires = int(time()) + 600
        if public:
            deadline = token.expires if isinstance(token, WorkspaceLink) else self.backend.grant.access.expires_at
            if deadline is not None:
                expires = min(expires, deadline)
        self.pending[key] = {"change": data, "public": public, "token": token, "expires": expires}
        clock = datetime.fromtimestamp(expires).strftime("%H:%M:%S")
        self.backend.log("收到工作区申请，等待本机审批")
        return result(
            {
                "status": "pending",
                "request_id": key,
                "expires": expires,
                "message": f"尚未执行。请在网关本机时间 {clock} 前打开「待审批」查看并决定。请勿重复提交。",
            }
        )

    async def admin(self, op, data):
        self.prune()
        key = data.get("request_id")
        if not isinstance(key, str):
            raise UserError("请选择一条申请或历史记录。")
        item = self.pending.get(key)
        entry = next((c for c in self.journal.entries if c["id"] == key), None)
        if op in ("history-preview", "undo") and entry:
            change = self.journal.reverse(entry)
        elif op in ("review", "approve", "reject") and item:
            change = item["change"]
        else:
            raise UserError("申请或记录已失效，请刷新后重试。")
        task = change["op"] == "request_tests"
        if op in ("review", "history-preview"):
            ticket = secrets.token_urlsafe(24)
            self.reviews[key] = (ticket, monotonic() + 180)
            result = {
                **summary(change),
                "confirm": ticket,
                "diff": subprocess.list2cmdline(TASK)
                if task
                else await asyncio.to_thread(diff, change["before"], change["after"]),
            }
            if change["op"] in GROUP_OPS:
                result["files"] = [
                    {
                        "path": path,
                        "kind": "deleted" if change["after"][path] is None
                        else "created" if change["before"][path] is None else "modified",
                        "before": change["before"][path],
                        "after": change["after"][path],
                        "diff": diff({path: change["before"][path]}, {path: change["after"][path]}),
                    }
                    for path in change["before"]
                ]
            return result
        if self.journal.recovery and op in ("approve", "undo"):
            raise UserError("上次修改未完成，请先处理恢复；未执行普通写入或撤销。")
        review = self.reviews.pop(key, None)
        if op != "reject" and (not review or data.get("confirm") != review[0]):
            raise UserError("请重新打开预览，核对后再确认。")
        if op == "undo":
            await settled(self.journal.commit, change)
            self.backend.log("已从本机历史恢复")
            return {}
        del self.pending[key]
        if len(self.results) >= 64:
            self.results.pop(next(iter(self.results)))
        outcome = {"status": "rejected" if op == "reject" else "running"}
        self.results[key] = {"public": item["public"], "token": item["token"], "result": outcome}
        if op == "reject":
            self.backend.log("本机已拒绝申请")
            return outcome
        if change["op"] not in self.backend.allowed() or not self.backend.check(
            item["public"], item["token"]
        ):
            outcome["status"] = "failed"
            raise UserError("权限已撤销。")
        def completed(value):
            if task:
                outcome["exit_code"] = value
            outcome["status"] = "completed"

        try:
            if task:
                await settled(run_check, self.journal, on_success=completed)
            else:
                await settled(self.journal.commit, change, on_success=completed)
        except BaseException:
            if outcome["status"] != "completed":
                outcome["status"] = "failed"
            raise
        self.backend.log("本机已批准并处理工作区申请")
        return outcome
