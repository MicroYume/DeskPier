"""Start local listeners first; only explicitly approved fixed routes can restore a Funnel."""

import asyncio
import logging
import os
import socket
import sys
from contextlib import nullcontext

import uvicorn
from mcp.server.transport_security import RequestBodyLimitMiddleware

from .config import ADMIN, EDGE, LOCAL, LOOPBACK, ROOT, Store
from .funnel import public_base
from .http import Panel, Transport
from .runtime import Hub
from .tray import Tray
from .tunnel import Tunnel

STATE = ROOT / ".state"


class Listener(uvicorn.Server):
    # asyncio.run owns Ctrl+C once for all three listeners.
    def capture_signals(self):
        return nullcontext()


def bind(port):
    sock = socket.socket(socket.AF_INET)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    sock.bind((LOOPBACK, port))
    return sock


def listener(app):
    return Listener(
        uvicorn.Config(
            app,
            proxy_headers=False,
            lifespan="off",
            ws="none",
            access_log=False,
            log_config=None,
            server_header=False,
            timeout_graceful_shutdown=5,
            limit_concurrency=64,
        )
    )


async def serve(hub, sockets, on_ready=None):
    local, admin, _ = [s.getsockname()[1] for s in sockets]
    panel = Panel(hub, admin, local)
    normal = RequestBodyLimitMiddleware(panel, 65536)
    image = RequestBodyLimitMiddleware(panel, 3 * 1024 * 1024)

    async def limited_panel(scope, receive, send):
        route = image if scope.get("path") in ("/api/approve-image", "/api/screen-frame") else normal
        await route(scope, receive, send)

    private, public = Transport(hub, port=local), Transport(hub, public=True)
    servers, tasks = [], []
    starts = []
    stop = asyncio.create_task(hub.shutdown.wait())
    front = None
    try:
        endpoints = [(limited_panel, sockets[1])]
        if os.name == 'nt' and os.environ.get('DESKPIER_MCP_ENGINE') == 'go':
            from .go_http import GoHTTP

            front = hub.http_front = GoHTTP(private, public)
            await front.start(sockets[0], sockets[2])
            tasks.append(front.reader)
            hub.log('gateway', 'MCP 监听已启动（Go）')
        else:
            endpoints.extend([(private, sockets[0]), (public, sockets[2])])
        for app, sock in endpoints:
            server = listener(app)
            servers.append(server)
            tasks.append(asyncio.create_task(server.serve(sockets=[sock])))
        while not all(s.started for s in servers):
            if any(t.done() for t in tasks):
                raise RuntimeError("监听失败")
            await asyncio.sleep(0.03)
        if any(t.done() for t in tasks):
            raise RuntimeError('监听失败')
        if on_ready:
            on_ready()
        starts = [
            asyncio.create_task(b.action("start", {})) for b in hub.backends.values() if b.spec.enabled
        ]

        async def restore():
            generation = hub.fixed.generation
            await hub.fixed.restore(starts_copy)
            if generation == hub.fixed.generation:
                await hub.addresses.restore()

        starts_copy = tuple(starts)
        starts.append(asyncio.create_task(restore()))
        await asyncio.wait([stop, *tasks], return_when=asyncio.FIRST_COMPLETED)
    finally:
        hub.disconnect_all()
        if hub.tray:
            hub.tray.stop()
        for s in servers:
            s.should_exit = True
        stop.cancel()
        for task in starts:
            task.cancel()
        if front:
            await front.close()
        await asyncio.gather(*tasks, *starts, stop, return_exceptions=True)
        await hub.close()
        for sock in sockets:
            sock.close()


def protect(key):
    if os.name == "nt":
        import win32crypt

        return win32crypt.CryptProtectData(key.encode(), None, None, None, None, 1)
    return key.encode()


def main():
    # The SDK, ASGI and child stderr may include URLs and user data. Only emit our event codes.
    logging.disable(logging.CRITICAL)
    STATE.mkdir(mode=0o700, exist_ok=True)
    key = STATE / "panel.key"
    try:
        sockets = [bind(p) for p in (LOCAL, ADMIN, EDGE)]
    except OSError:
        print("端口被占用，请先检查 18766、18767、18768。")
        return 1
    try:
        hub = Hub(Store(), public_base())
        if os.name == "nt":
            hub.tunnel = Tunnel(hub)

        def ready():
            key.write_bytes(protect(hub.admin_token))
            if os.name == "nt":
                hub.tray = Tray(hub)
                hub.tray.thread.start()
            print("网关已启动。请双击“打开面板”，按 Ctrl+C 停止。", flush=True)

        asyncio.run(serve(hub, sockets, ready))
    except KeyboardInterrupt:
        pass
    except Exception:  # noqa: BLE001 - startup errors may include private configuration
        print("启动失败，请检查 servers.json 格式、目录权限与运行环境。")
        return 1
    finally:
        key.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
