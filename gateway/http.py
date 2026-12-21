"""Separate ASGI listeners. Never dispatch admin requests on either MCP port."""

import asyncio
import json
import os
import re
import secrets
import ssl
from hmac import compare_digest
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from pydantic import ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from .config import ADMIN, LOCAL, LOOPBACK, UserError, unique_fields
from .course_link import capability_digest
from .runtime import SERVER_VERSION, caller, transport_receive
from .workspace import add_folder, inspect_folder
from .workspace.desktop import pick_directory

STATIC = Path(__file__).with_name("static")
FILES = {
    "/": ("index.html", "text/html"),
    "/capture.js": ("capture.js", "text/javascript"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/gateway.ico": ("gateway.ico", "image/x-icon"),
}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
}


def bearer(request):
    values = request.headers.getlist("authorization")
    if len(values) == 1 and values[0][:7].lower() == "bearer ":
        return values[0][7:]
    return ""


def mcp_bearer(request, backend, public):
    """Resolve only the selected listener's live key. Backend.check still authorizes every use."""
    fingerprint = request.scope.get('extensions', {}).pop('deskpier.bearer', None)
    if fingerprint is None:
        return bearer(request)
    if not backend:
        return ''
    if public:
        access = backend.grant and backend.grant.access
        keys = (access and access.token,)
    else:
        keys = (backend.local_token, backend.workspace and backend.workspace.access.key)
    return next((key for key in keys if key and compare_digest(capability_digest(key), fingerprint)), '')


def local_request(request, port):
    host = f"{LOOPBACK}:{port}"
    return (
        request.headers.getlist("host") == [host]
        and request.headers.get("origin", "http://" + host) == "http://" + host
        and not any(
            h.lower().startswith(("x-forwarded-", "forwarded", "tailscale-")) for h in request.headers
        )
    )


class Panel:
    def __init__(self, hub, port=ADMIN, local=LOCAL):
        self.hub, self.port, self.local = hub, port, local
        self.tickets = {}
        self.picker = asyncio.Lock()
        bundle = STATIC.parents[1] / "web" / "build" / "overview.js"
        self.overview = bundle.read_bytes() if bundle.is_file() and bundle.resolve() == bundle else None

    async def probe(self, backend):
        if backend.state != "running":
            raise UserError("请先启动服务。")
        url = f"http://{LOOPBACK}:{self.local}/mcp/{backend.sid}"
        headers = {"Authorization": "Bearer " + backend.local_token}
        # This probe is HTTP on a fixed loopback address. Don't synchronously
        # read the system CA bundle on every click. TLS still requires a valid
        # certificate and has no trusted roots on this dedicated client.
        loopback_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            async with (
                httpx.AsyncClient(headers=headers, trust_env=False, timeout=6, verify=loopback_tls) as client,
                streamable_http_client(url, http_client=client) as streams,
                ClientSession(*streams[:2]) as session,
            ):
                init = await session.initialize()
                tools = await session.list_tools()
        except (ExceptionGroup, OSError, httpx.HTTPError, TimeoutError):
            raise UserError("本机握手失败，请检查服务状态。") from None
        if [t.name for t in tools.tools] != backend.allowed():
            raise UserError("客户端看到的工具与当前设置不一致，请重试。")
        return JSONResponse({"protocol": init.protocolVersion, "count": len(tools.tools)})

    async def api(self, request):
        hub = self.hub
        if request.method != "POST" or request.headers.get("content-type") != "application/json":
            return Response(status_code=405)
        op = request.url.path.removeprefix("/api/")
        if op == "redeem":
            ticket = bearer(request)
            if self.tickets.pop(ticket, 0) <= monotonic():
                return Response(status_code=401)
            return JSONResponse({"value": hub.admin_token})
        if not compare_digest(bearer(request).encode(), hub.admin_token.encode()):
            return Response(status_code=401)
        data = await request.json()
        if not isinstance(data, dict):
            return Response(status_code=400)
        if op == "ticket":
            key = secrets.token_urlsafe(28)
            self.tickets = {k: v for k, v in self.tickets.items() if v > monotonic()}
            self.tickets[key] = monotonic() + 60
            return JSONResponse({"value": key})
        if op == "network" and hub.tunnel:
            await hub.tunnel.refresh()
            return JSONResponse({"base": hub.base})
        if op == "emergency-stop":
            warning = hub.emergency_stop()
            return JSONResponse({"warning": warning} if warning else {})
        if op in ("disconnect-all", "shutdown"):
            warning = hub.disconnect_all(pause=op == "disconnect-all")
            if op == "shutdown":
                hub.shutdown.set()
            return JSONResponse({"warning": warning} if warning else {})
        if op == "address":
            return JSONResponse(await hub.addresses.action(data))
        if op == "library":
            return JSONResponse(await hub.library.update(data))
        if op == "state":
            return JSONResponse(
                {
                    "library": hub.library.snapshot(),
                    "addresses": hub.addresses.snapshot(),
                    "json_import": True,
                    "workspaces": os.name == "nt",
                    "import_formats": ["mcpServers", "servers", "mcp_servers"],
                    "version": SERVER_VERSION,
                    **({"overview": True} if self.overview else {}),
                    "tunnel": hub.tunnel.info() if hub.tunnel else None,
                    "tray": bool(hub.tray and hub.tray.available),
                    "servers": [b.info() for b in hub.backends.values()],
                    "logs": list(hub.events),
                    "local": f"http://{LOOPBACK}:{self.local}",
                    "base": hub.base,
                }
            )
        if op == "pick-folder" and os.name == "nt":
            if self.picker.locked():
                raise UserError("已有选择窗口，请先完成目录选择。")
            async with self.picker:
                return JSONResponse({"path": await asyncio.to_thread(pick_directory)})
        if op == "add-folder" and os.name == "nt":
            try:
                folder = await asyncio.to_thread(inspect_folder, data.get("path"))
            except UserError:
                raise
            except Exception:  # noqa: BLE001 - do not disclose Windows paths or error details
                raise UserError("无法读取此文件夹，请选择本机普通目录。") from None
            sid = add_folder(hub.store, folder, data.get("title", ""))
            hub.register(sid)
            hub.log(sid, "已添加只读工作区")
            await hub.backends[sid].action("start", {})
            return JSONResponse({"id": sid})
        if op == "preview-json":
            return JSONResponse({"items": hub.store.preview_json(data.get("text"))})
        if op == "preview":
            return JSONResponse({"items": hub.store.preview()})
        if op in ("import", "import-json"):
            if op == "import-json":
                sid = hub.store.add_json(data.get("text"), data.get("key"))
            else:
                sid = hub.store.add(data.get("key"), data.get("fingerprint"))
            hub.register(sid)
            hub.log(sid, "导入配置，等待启动")
            return JSONResponse({"id": sid})
        backend = hub.backends.get(data.get("id"))
        if backend and op == "probe":
            return await self.probe(backend)
        if backend:
            return JSONResponse(await backend.action(op, data))
        return Response(status_code=404)

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        path = scope["path"]
        if not local_request(request, self.port):
            response = Response(status_code=403)
        elif self.overview and path == "/overview.js" and request.method == "GET":
            response = Response(self.overview, media_type="text/javascript")
        elif path in FILES and request.method == "GET":
            filename, mime = FILES[path]
            response = Response((STATIC / filename).read_bytes(), media_type=mime)
        elif path.startswith("/api/"):
            try:
                response = await self.api(request)
            except UserError as exc:
                response = JSONResponse({"error": str(exc)}, 409)
            except (ValueError, OSError, TypeError, KeyError):
                response = JSONResponse({"error": "操作失败，请检查配置或文件权限。"}, 400)
        else:
            response = Response(status_code=404)
        response.headers.update(HEADERS)
        await response(scope, receive, send)


def auth_route(path, backends):
    routes = [
        (r"/\.well-known/oauth-protected-resource/mcp/([^/]+)", "resource"),
        (r"/\.well-known/oauth-authorization-server/(?:oauth|mcp)/([^/]+)", "metadata"),
        (r"/(?:oauth|mcp)/([^/]+)/\.well-known/oauth-authorization-server", "metadata"),
        (r"/mcp/([^/]+)/\.well-known/oauth-protected-resource", "resource"),
        (r"/oauth/([^/]+)/(authorize|token|register|consent)", None),
    ]
    for pattern, action in routes:
        match = re.fullmatch(pattern, path)
        if match:
            backend = backends.get(match[1])
            return (backend.grant if backend and not backend.fixed_link else None), action or match[2]
    # A root discovery fallback is unambiguous only when a single service is public.
    grants = [b.grant for b in backends.values() if b.grant]
    # A session URL is a second resource with no OAuth discovery at the root.
    if len(grants) == 1 and not grants[0].session_link:
        if path == "/.well-known/oauth-protected-resource":
            return grants[0], "resource"
        if path == "/.well-known/oauth-authorization-server":
            return grants[0], "metadata"
    return None, None


# Use fixed labels only. Never record caller-supplied paths, headers, queries or bodies.
OAUTH_EVENTS = {
    "resource": "资源发现",
    "metadata": "授权发现",
    "register": "客户端注册",
    "authorize": "发起授权",
    "consent": "配对页面",
    "token": "令牌交换",
}


# Inspect only unauthenticated requests. Authenticated requests reach the SDK
# with their original ASGI receive function and body untouched.
PROBE_METHODS = ("initialize", "notifications/initialized", "tools/list", "tools/call", "ping")
PROBE_LIMIT = 8192
PROBE_TIMEOUT = 3.0  # Funnel can deliver POST headers well ahead of the first body fragment.


async def read_probe(request):
    if request.method != "POST":
        return request.method if request.method in (
            "HEAD",
            "GET",
            "OPTIONS",
            "DELETE",
        ) else "其他 HTTP", None
    if request.headers.get("content-length") == "0":
        return "POST 空请求", None
    if request.headers.get("expect"):
        return "POST 未读取", None
    body = bytearray()
    try:
        if int(request.headers.get("content-length", "0")) > PROBE_LIMIT:
            return "POST 超限", None
        async with asyncio.timeout(PROBE_TIMEOUT):
            async for chunk in request.stream():
                if len(chunk) + len(body) > PROBE_LIMIT:
                    return "POST 超限", None
                body.extend(chunk)
        if not body:
            return "POST 空请求", None
        obj = json.loads(body, object_pairs_hook=unique_fields)
    except TimeoutError:
        return "POST 超时", None
    except (ClientDisconnect, ValueError, RecursionError, UserError):
        return "POST 无法解析", None
    method = obj.get("method") if isinstance(obj, dict) else None
    return "POST " + (method if method in PROBE_METHODS else "其他"), obj


def passive_probe(request, receive):
    """Observe small unactivated session POSTs without consuming or replaying ASGI messages."""
    if request.method != "POST":
        method = request.method if request.method in ("HEAD", "GET", "OPTIONS", "DELETE") else "其他 HTTP"
        return receive, lambda: method
    if request.headers.get("expect"):
        return receive, lambda: "POST 未读取"
    try:
        size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return receive, lambda: "POST 未完整观测"
    if size < 0:
        return receive, lambda: "POST 未完整观测"
    if size > PROBE_LIMIT:
        return receive, lambda: "POST 超限"
    if request.headers.get("content-length") == "0":
        return receive, lambda: "POST 空请求"

    body = bytearray()
    complete = False
    overflow = False

    async def observed_receive():
        nonlocal complete, overflow
        message = await receive()
        if message["type"] == "http.request":
            chunk = message.get("body", b"")
            if not overflow:
                if len(body) + len(chunk) <= PROBE_LIMIT:
                    body.extend(chunk)
                else:
                    overflow = True
                    body.clear()
            if not message.get("more_body", False):
                complete = True
        return message

    def label():
        if overflow or not complete:
            return "POST 未完整观测"
        if not body:
            return "POST 空请求"
        try:
            obj = json.loads(body, object_pairs_hook=unique_fields)
        except (ValueError, RecursionError, UserError):
            return "POST 无法解析"
        method = obj.get("method") if isinstance(obj, dict) else None
        allowed = (
            "initialize",
            "notifications/initialized",
            "tools/list",
        )
        return "POST " + (method if method in allowed else "其他")

    return observed_receive, label


def handshake(obj, sid):
    """An anonymous handshake never forwards a request to an MCP backend."""
    if (
        not isinstance(obj, dict)
        or obj.get("jsonrpc") != "2.0"
        or set(obj) - {"jsonrpc", "id", "method", "params"}
    ):
        return None
    try:
        if obj.get("method") == "notifications/initialized" and "id" not in obj:
            types.InitializedNotification.model_validate(obj)
            return Response(status_code=202, headers={"Cache-Control": "no-store"})
        if obj.get("method") != "initialize":
            return None
        request = types.JSONRPCRequest.model_validate(obj)
        init = types.InitializeRequest.model_validate(obj)
    except ValidationError:
        return None
    version = init.params.protocolVersion
    result = {
        "protocolVersion": version
        if version in SUPPORTED_PROTOCOL_VERSIONS
        else types.LATEST_PROTOCOL_VERSION,
        "serverInfo": {"name": sid, "version": SERVER_VERSION},
        "capabilities": {"experimental": {}, "tools": {"listChanged": False}},
    }
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request.id, "result": result}, headers={"Cache-Control": "no-store"}
    )


def discovery_kind(path):
    if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"):
        return "根路径"
    if path.startswith("/.well-known/"):
        return "前缀路径"
    return "子路径"


def link_candidate(scope):
    # Private transport metadata, never supplied by HTTP headers. Consume it
    # here so neither a URL credential nor its digest reaches the SDK.
    binding = scope.get('extensions', {}).pop('deskpier.capability', None)
    if scope.get('query_string'):
        return None
    if binding is not None:
        return binding if scope['path'] == '/session/' else None
    match = re.fullmatch(r'/([a-z][a-z0-9-]{0,31})/([a-zA-Z0-9_-]{43})', scope['path'])
    if match:
        return match[1], capability_digest(match[2])
    return None


class Transport:
    def __init__(self, hub, public=False, port=LOCAL):
        self.hub, self.public, self.port = hub, public, port
        self.oauth_app = RequestBodyLimitMiddleware(self.oauth, 32768)

    async def temporary_session(self, request, scope, receive, send):
        # Only an exact, unexpired 256-bit URL capability can access this route.
        # Never log the path or allow a session credential on an OAuth endpoint.
        link = route = None
        if binding := link_candidate(scope):
            slug, fingerprint = binding
            if slug == 'session':
                for b in self.hub.backends.values():
                    candidate = b.grant and b.grant.session_link
                    if (candidate and compare_digest(candidate.digest, fingerprint)
                            and b.check(True, candidate, discovery=True)):
                        link = candidate
                        break
            else:
                route = self.hub.addresses.lookup_digest(slug, fingerprint)
        if link and not link.active:
            receive, probe_label = passive_probe(request, receive)
            original_send = send
            logged = False

            async def observed_send(message):
                nonlocal logged
                if message["type"] == "http.response.start" and not logged:
                    logged = True
                    try:
                        label = probe_label()
                    except Exception:  # noqa: BLE001 - diagnostics must never affect transport
                        label = None
                    if label is not None:
                        try:
                            prefix = "固定入口" if getattr(link, "fixed", False) else "临时入口"
                            b.log(f"{prefix} {label} {message['status']}")
                        except Exception:  # noqa: BLE001 - diagnostics must never affect transport
                            pass
                        try:
                            if b.check(True, link, discovery=True):
                                link.observe(label, message["status"])
                        except Exception:  # noqa: BLE001 - diagnostics must never affect transport
                            pass
                await original_send(message)

            send = observed_send
        if not link and not route:
            response = Response(status_code=404, headers=HEADERS)
        elif "authorization" in request.headers or request.headers.getlist("origin") not in (
            [],
            [self.hub.base],
            ["https://gemini.google.com"],
        ):
            response = Response(status_code=403, headers=HEADERS)
        elif request.method == "HEAD":
            response = Response(status_code=200, headers=HEADERS)
        elif request.method != "POST":
            response = Response(status_code=405, headers={**HEADERS, "Allow": "POST, HEAD"})
        else:

            async def no_store(message):
                if message["type"] == "http.response.start":
                    message = {
                        **message,
                        "headers": [
                            *message["headers"],
                            (b"cache-control", b"no-store"),
                            (b"referrer-policy", b"no-referrer"),
                        ],
                    }
                await send(message)

            guard = caller.set((True, route or link))
            stream = transport_receive.set(receive)
            try:
                # Strip the capability before handing off to the SDK.
                clean = {**scope, "path": "/session", "raw_path": b"/session"}
                target = route or b.mcp
                return await target.handle_request(clean, receive, no_store)
            finally:
                transport_receive.reset(stream)
                caller.reset(guard)
        await response(scope, receive, send)

    async def oauth(self, scope, receive, send):
        backends = {b.public_id: b for b in self.hub.backends.values() if b.grant}
        grant, action = auth_route(scope["path"], backends)
        if not grant:
            path = scope["path"]
            if (
                path in (
                    "/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-authorization-server",
                )
                or re.fullmatch(
                    r"/\.well-known/(?:oauth-protected-resource|oauth-authorization-server)"
                    r"/session/[a-zA-Z0-9_-]{43}",
                    path,
                )
            ) and any(b.grant and b.grant.session_link for b in self.hub.backends.values()):
                try:
                    self.hub.log("gateway", f"临时接入 OAuth 探测 404（{discovery_kind(path)}）")
                except Exception:  # noqa: BLE001 - diagnostics must never affect transport
                    pass
            elif path.startswith(("/oauth/", "/.well-known/", "/mcp/")):
                stage = OAUTH_EVENTS.get(action, "其他路径")
                self.hub.log("gateway", f"未匹配授权入口 404（{stage}）")
            else:
                self.hub.log("gateway", "未知公网入口 404")
            response = Response(status_code=404)
        else:
            try:
                response = await grant.handle(Request(scope, receive), action)
            except Exception:  # noqa: BLE001 - never include SDK exception text in public error responses
                response = JSONResponse({"error": "invalid_request"}, 400)
            stage = OAUTH_EVENTS[action]
            if action == "consent" and scope["method"] == "POST":
                stage = "提交配对"
            if (
                action == "authorize"
                and response.status_code == 302
                and not response.headers.get("location", "").startswith(grant.issuer + "/consent?")
            ):
                stage = "授权参数被拒"
            detail = ""
            if action in ("resource", "metadata"):
                detail = f"（{discovery_kind(scope['path'])}）"
            backends[grant.sid].log(f"{stage} {response.status_code}{detail}")
            response.headers.update(HEADERS)
            if action == "consent":
                # no-referrer makes browsers send Origin: null on form POSTs. Send
                # only the origin, never the ticket URL. Keep redirects no-referrer.
                if scope["method"] == "GET" and response.status_code == 200:
                    response.headers["Referrer-Policy"] = "strict-origin"
                response.headers["Content-Security-Policy"] = (
                    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
                )
        await response(scope, receive, send)

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        base = self.hub.base
        if self.public:
            if not base or request.headers.getlist("host") != [urlsplit(base).netloc]:
                self.hub.log("gateway", "主机不匹配 404")
                return await Response(status_code=404)(scope, receive, send)
        elif not local_request(request, self.port):
            return await Response(status_code=403)(scope, receive, send)
        path = scope["path"]
        if self.public and path.startswith("/vision-probe/"):
            # Only the synthetic trial issues these single-use URLs. No filesystem or capture fallback.
            if (request.method in ("GET", "HEAD") and not scope.get("query_string")
                    and re.fullmatch(r"/vision-probe/[A-Za-z0-9_-]{43}\.png", path)):
                for backend in self.hub.backends.values():
                    if backend.workspace:
                        png = backend.workspace.vision.fetch(base + path, request.method)
                        if png is not None:
                            return await Response(png, media_type="image/png", headers=HEADERS)(scope, receive, send)
            return await Response(status_code=404, headers=HEADERS)(scope, receive, send)
        if self.public and (path.startswith("/session/") or (
                not path.startswith(("/mcp/", "/oauth/")) and
                re.fullmatch(r"/[a-z][a-z0-9-]{0,31}/[a-zA-Z0-9_-]{43}", path))):
            return await self.temporary_session(request, scope, receive, send)
        match = re.fullmatch("/mcp/([^/]+)", path)
        if self.public and not match:
            return await self.oauth_app(scope, receive, send)
        if self.public:
            b = next((b for b in self.hub.backends.values() if b.public_id == match[1] and not b.fixed_link), None)
        else:
            b = match and self.hub.backends.get(match[1])
        token = mcp_bearer(request, b, self.public)
        if not b or (self.public and not b.grant):
            response = Response(status_code=404)
        elif self.public and request.headers.get("origin") not in (
            None,
            base,
            "https://gemini.google.com",
        ):
            response = Response(status_code=403)
        elif (
            self.public
            and request.method == "GET"
            and b.spec.allow_protocol_probe
            and "authorization" not in request.headers
        ):
            # Stateless MCP endpoints have no event stream. A 401 here makes
            # clients try to authorize an operation we do not support.
            response = Response(status_code=405, headers={"Allow": "POST"})
        elif not b.check(self.public, token):
            response = (
                b.grant.challenge(invalid="authorization" in request.headers)
                if self.public
                else Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            )
        elif request.method != "POST":
            response = Response(status_code=405, headers={"Allow": "POST"})
        else:
            guard = caller.set((self.public, token))
            try:
                return await b.mcp.handle_request(scope, receive, send)
            finally:
                caller.reset(guard)
        if self.public:
            if not b or not b.grant:
                self.hub.log("gateway", "未开放 MCP 路由 404")
            else:
                detail = "（GET）" if request.method == "GET" else ""
                if response.status_code == 401:
                    grant = b.grant
                    kind, obj = await read_probe(request)
                    invalid = "，无效凭据" if "authorization" in request.headers else ""
                    if not grant or b.grant is not grant:
                        return await Response(status_code=404)(scope, receive, send)
                    if b.spec.allow_protocol_probe and not invalid and b.state == "running":
                        response = handshake(obj, b.public_id) or response
                    detail = f"（{kind}{invalid}）"
                b.log(f"MCP 入口 {response.status_code}{detail}")
        await response(scope, receive, send)
