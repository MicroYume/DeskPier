"""Local-only controls for a foreground Funnel. Only our own process can be stopped."""

import asyncio
import subprocess
from urllib.parse import urlsplit

from . import funnel
from .config import EDGE, LOOPBACK, UserError

TARGET = f"http://{LOOPBACK}:{EDGE}"
NO_NETWORK = "请安装并登录 Tailscale，连接后点「重新检测」。"
FAILED = "转发未就绪。请确认 Tailscale 已允许 Funnel。首次授权可用「临时公网联调.bat」查看提示。"


def classify(config, host):
    """Refuse to share any ambiguous or unrelated 8443 configuration."""
    foreground = config.get("Foreground") or {}
    states = [classify(child, host) for child in foreground.values()]
    if funnel.in_use({k: v for k, v in config.items() if k != "Foreground"}):
        rule = (config.get("Web") or {}).get(host, {})
        handlers = rule.get("Handlers") or {}
        proxy = handlers.get("/", {}).get("Proxy", "")
        matches = (
            (config.get("TCP") or {}).get(funnel.PORT, {}).get("HTTPS") is True
            and (config.get("AllowFunnel") or {}).get(host) is True
            and list(handlers) == ["/"]
            and proxy.rstrip("/") == TARGET
            and all(
                k == host or not k.endswith(":" + funnel.PORT)
                for f in ("Web", "AllowFunnel")
                for k in config.get(f) or {}
            )
        )
        states.append("gateway" if matches else "busy")
    if "busy" in states or states.count("gateway") > 1:
        return "busy"
    return "gateway" if "gateway" in states else "free"


def inspect_route(base):
    if not base or funnel.public_base() != base:
        raise UserError("Tailscale 已断开或域名有变化，请重新检测。")
    try:
        host = urlsplit(base).netloc
        states = [classify(funnel.query(mode, "status"), host) for mode in ("serve", "funnel")]
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        raise UserError("读取 Tailscale 状态失败，请确认已连接后重试。") from None
    if "busy" in states:
        raise UserError("8443 已被其他转发占用，现有规则已保留。请检查 Tailscale 设置。")
    if states == ["gateway", "free"]:
        raise UserError("8443 已有转发，请检查 Tailscale 设置。")
    return states[1] == "gateway"


class Foreground:
    """Keep the foreground child in a Windows kill-on-close job, including on gateway crashes."""

    def __init__(self):
        import win32api
        import win32con
        import win32job

        self.job = win32job.CreateJobObject(None, "")
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(self.job, kind)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(self.job, kind, info)
        self.proc = subprocess.Popen(
            [funnel.EXE, "funnel", "--https=" + funnel.PORT, TARGET],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            handle = win32api.OpenProcess(
                win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, self.proc.pid
            )
            try:
                win32job.AssignProcessToJobObject(self.job, handle)
            finally:
                handle.Close()
        except Exception:
            self.proc.terminate()
            raise

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        self.job.Close()


class Tunnel:
    def __init__(self, hub):
        self.hub = hub
        self.mode = "idle"
        self.error = ""
        self.child = None
        self.watch = None
        self.lock = asyncio.Lock()
        self.generation = 0

    def info(self):
        return {"mode": self.mode, "error": self.error}

    def routes(self):
        return [b for b in self.hub.backends.values() if b.grant]

    def in_use(self):
        return bool(self.routes() or self.hub.addresses.active)

    async def refresh(self):
        async with self.lock:
            base = await asyncio.to_thread(funnel.public_base)
            if self.in_use() and self.hub.base != base:
                self.disconnect("Tailscale 域名已变化，原公网授权已撤销。")
            else:
                self.error = "" if base else NO_NETWORK
            self.hub.base = base

    def disconnect(self, error=""):
        self.generation += 1
        self.hub.addresses.disconnect()
        for b in self.routes():
            b.grant = None
            b.log("已撤销公网授权")
        if self.watch and self.watch is not asyncio.current_task():
            self.watch.cancel()
        self.watch = None
        if self.child:
            self.child.close()
            self.child = None
        self.mode = "idle"
        self.error = error
        if error:
            self.hub.log("gateway", error)

    def release_if_unused(self):
        if self.mode in ("managed", "external") and not self.in_use():
            self.disconnect()

    async def connect(self, backend, data):
        def validate():
            if (
                not self.hub.base
                or data.get("base") != self.hub.base
                or backend.grant
                or backend.state != "running"
                or not backend.allowed()
                or data.get("confirm") != backend.allowed()
                or data.get("others") != [b.sid for b in self.routes()]
            ):
                raise UserError("服务、网址或权限已变化，请刷新后重新确认。")

        await self.ensure(validate, lambda: backend.open_route(data))
        backend.log("自动转发已就绪" if self.child else "已复用现有转发")

    async def ensure(self, validate, publish):
        epoch = self.generation
        async with self.lock:
            def check():
                if epoch != self.generation or self.hub.shutdown.is_set():
                    raise UserError("连接已取消。")
                validate()

            check()
            if self.mode == "idle" and self.in_use():
                raise UserError("请先关闭手动开启的公网路由，再使用自动连接。")
            self.error = ""
            try:
                active = await asyncio.to_thread(inspect_route, self.hub.base)
                check()
                if self.mode != "idle":
                    if not active or (self.child and not self.child.alive()):
                        self.disconnect("转发已断开，已撤销公网授权。")
                        raise UserError(self.error)
                elif active:
                    self.mode = "external"
                else:
                    self.mode = "starting"
                    try:
                        self.child = Foreground()
                    except Exception:  # noqa: BLE001 - hide native process details from the API
                        raise UserError(FAILED) from None
                    async with asyncio.timeout(16):
                        while True:
                            await asyncio.sleep(0.4)
                            check()
                            if not self.child.alive():
                                raise UserError(FAILED)
                            active = await asyncio.to_thread(inspect_route, self.hub.base)
                            check()
                            if active and self.child.alive():
                                break
                    self.mode = "managed"
                check()
                publish()
                if not self.watch:
                    self.watch = asyncio.create_task(self.monitor())
            except (UserError, TimeoutError, OSError) as exc:
                if epoch == self.generation and not self.in_use():
                    self.disconnect(str(exc) if isinstance(exc, UserError) else FAILED)
                if isinstance(exc, TimeoutError):
                    raise UserError(FAILED) from None
                raise
            finally:
                if self.mode == "starting":
                    self.disconnect()

    async def monitor(self):
        counter = 0
        while True:
            await asyncio.sleep(1)
            if self.child and not self.child.alive():
                break
            counter += 1
            if counter % 15 == 0:
                try:
                    if not await asyncio.to_thread(inspect_route, self.hub.base):
                        break
                except UserError:
                    break
        self.disconnect("转发已断开，已撤销公网授权。请检查 Tailscale 后重新连接。")
