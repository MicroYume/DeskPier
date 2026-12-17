"""A short-lived OAuth issuer for one service, discarded when the route closes."""

import base64
import hmac
import re
import secrets
from html import escape
from time import time
from urllib.parse import unquote

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

GOOGLE_CALLBACK = re.compile(
    r"https://oauth-redirect(?:-sandbox|-test)?\.googleusercontent\.com/[ra]/[A-Za-z0-9._~/-]+"
)


class ManualClient(OAuthClientInformationFull):
    """Gemini supplies the exact project callback only at authorization time."""

    def validate_redirect_uri(self, redirect_uri):
        if redirect_uri is None or not GOOGLE_CALLBACK.fullmatch(str(redirect_uri)):
            raise InvalidRedirectUriError("Expected an explicit Gemini callback")
        if self.redirect_uris is not None:
            return super().validate_redirect_uri(redirect_uri)
        return redirect_uri


def reject(status=400):
    return JSONResponse({"error": "invalid_request"}, status)


class Grant:
    def __init__(self, base, sid, tools):
        self.base, self.sid = base, sid
        self.tools = sorted(tools)
        self.resource = f"{base}/mcp/{sid}"
        self.issuer = f"{base}/oauth/{sid}"
        self.clients, self.pending, self.codes = {}, {}, {}
        self.access = self.refresh = None
        self._course_link = self._workspace_link = None
        self.manual = None
        self.pin, self.deadline = "", 0
        options = ClientRegistrationOptions(enabled=True, valid_scopes=["mcp"], default_scopes=["mcp"])
        self.registration = RegistrationHandler(self, options=options)
        self.authorizer = AuthorizationHandler(self)
        self.token_handler = TokenHandler(self, ClientAuthenticator(self))
        self.metadata = build_metadata(AnyHttpUrl(self.issuer), None, options, RevocationOptions())
        self.metadata.token_endpoint_auth_methods_supported = [
            "client_secret_post",
            "client_secret_basic",
            "none",
        ]

    @property
    def course_link(self):
        if self._course_link and self._course_link.expired():
            self._course_link = None
        return self._course_link

    @course_link.setter
    def course_link(self, link):
        self._course_link = link

    @property
    def workspace_link(self):
        if self._workspace_link and (self.refresh or self._workspace_link.expired()):
            self._workspace_link = None
        return self._workspace_link

    @workspace_link.setter
    def workspace_link(self, link):
        self._workspace_link = link

    @property
    def session_link(self):
        return self.course_link or self.workspace_link

    def manual_id(self):
        self.prune()
        if not self.manual:
            self.manual = ManualClient(
                client_id=secrets.token_urlsafe(24),
                client_secret=secrets.token_urlsafe(36),
                client_id_issued_at=int(time()),
                token_endpoint_auth_method="client_secret_post",
                redirect_uris=None,
                scope="mcp",
            )
        else:
            self.manual.client_id_issued_at = int(time())
        return self.manual.client_id

    def manual_secret(self, client_id):
        self.prune()
        if self.manual and self.manual.client_id == client_id:
            return self.manual.client_secret
        return None

    def pair(self):
        self.pin = secrets.token_urlsafe(16)
        self.deadline = time() + 300
        return self.pin

    def prune(self):
        now = time()
        for key, (end, _, _) in list(self.pending.items()):
            if now > end:
                self.pending.pop(key)
        for key, code in list(self.codes.items()):
            if now > code.expires_at:
                self.codes.pop(key)

        def expired(client):
            return client.client_id_issued_at + 900 <= now and not (
                self.refresh
                and self.refresh.client_id == client.client_id
                and self.refresh.expires_at > now
            )

        if self.manual and expired(self.manual):
            self.manual = None
        for key, client in list(self.clients.items()):
            if expired(client):
                self.clients.pop(key)

    async def register_client(self, client_info):
        self.prune()
        if not client_info.redirect_uris or not all(
            GOOGLE_CALLBACK.fullmatch(str(u)) for u in client_info.redirect_uris
        ):
            raise RegistrationError("invalid_redirect_uri", "Expected a Gemini redirect URI")
        if len(self.clients) >= 64 or client_info.token_endpoint_auth_method not in (
            "client_secret_post",
            "client_secret_basic",
            "none",
        ):
            raise RegistrationError("invalid_client_metadata")
        self.clients[client_info.client_id] = client_info

    async def get_client(self, client_id):
        self.prune()
        if self.manual and client_id == self.manual.client_id:
            return self.manual
        return self.clients.get(client_id)

    async def authorize(self, client, params):
        if params.resource not in (None, self.resource) or not re.fullmatch(
            r"[\w-]{43}", params.code_challenge, re.ASCII
        ):
            raise AuthorizeError("invalid_request")
        if len(self.pending) >= 64:
            raise AuthorizeError("temporarily_unavailable")
        ticket = secrets.token_urlsafe(32)
        self.pending[ticket] = (time() + 300, client.client_id, params)
        return f"{self.issuer}/consent?ticket={ticket}"

    async def consent(self, request):
        self.prune()
        ticket = request.query_params.get("ticket")
        if ticket not in self.pending:
            return HTMLResponse("授权链接已失效，请重新连接。", 400)
        _, client, params = self.pending[ticket]
        if request.method == "GET":
            return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
            <meta name="viewport" content="width=device-width,initial-scale=1"><title>授权 Gemini</title>
            <style>body{{margin:12vh auto;max-width:30rem;padding:1.5rem;font:16px/1.75 system-ui;color:#18352e;overflow-wrap:anywhere}}input,button{{font:inherit;padding:.6rem;width:100%;box-sizing:border-box;margin-top:1rem}}button{{background:#146453;color:white;border:0;cursor:pointer}}</style>
            <h1>允许 Gemini 访问 {escape(self.sid)}？</h1><p>可调用你在本机面板勾选的 {len(self.tools)} 个工具。请先在面板核对清单。</p>
            <p>调用结果会发送给 Google。仅在你刚刚从 Gemini 发起连接时继续。请核对回调地址。</p>
            <code>{escape(str(params.redirect_uri))}</code>
            <form method="post"><label>本机面板生成的一次性配对码<input required autocomplete="off" type="password" name="pin"></label><button>同意并连接</button></form></html>""")
        if request.headers.getlist("origin") != [self.base]:
            return HTMLResponse(
                '<meta charset="utf-8"><title>请重新连接 Gemini</title>'
                "无法核对授权页的来源。请关闭此页，从 Gemini 重新发起连接，再到网关面板生成新配对码。",
                status_code=403,
            )
        pin = str((await request.form()).get("pin", "")).strip()
        if (
            not self.pin
            or time() > self.deadline
            or not hmac.compare_digest(pin.encode(), self.pin.encode())
        ):
            return HTMLResponse("配对码有误或已过期，请返回后重试。", 403)
        registered = await self.get_client(client)
        if not registered or self.pending.pop(ticket, None) is None:
            return reject()
        # Only the local user's successful consent pins a manually configured callback.
        if isinstance(registered, ManualClient):
            registered.redirect_uris = [params.redirect_uri]
        self.pin = ""
        self.pending.clear()
        code = secrets.token_urlsafe(32)
        self.codes = {
            code: AuthorizationCode(
                code=code,
                scopes=["mcp"],
                expires_at=time() + 90,
                client_id=client,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.resource,
            )
        }
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 303
        )

    async def load_authorization_code(self, client, authorization_code):
        return self.codes.get(authorization_code)

    async def exchange_authorization_code(self, client, authorization_code):
        if self.codes.pop(authorization_code.code, None) is not authorization_code:
            raise TokenError("invalid_grant")
        return self.issue(client.client_id)

    def issue(self, client_id):
        common = {"client_id": client_id, "scopes": ["mcp"], "resource": self.resource}
        self.access = AccessToken(token=secrets.token_urlsafe(32), expires_at=int(time()) + 3600, **common)
        self.refresh = RefreshToken(
            token=secrets.token_urlsafe(40), expires_at=int(time()) + 86400 * 30, **common
        )
        return OAuthToken(
            access_token=self.access.token,
            refresh_token=self.refresh.token,
            expires_in=3600,
            scope="mcp",
        )

    async def load_refresh_token(self, client, refresh_token):
        if (
            self.refresh
            and self.refresh.client_id == client.client_id
            and hmac.compare_digest(self.refresh.token.encode(), refresh_token.encode())
        ):
            return self.refresh

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        if refresh_token is not self.refresh:
            raise TokenError("invalid_grant")
        return self.issue(client.client_id)

    def accepts(self, token):
        return bool(
            self.access
            and time() < self.access.expires_at
            and hmac.compare_digest(token.encode(), self.access.token.encode())
        )

    def challenge(self, *, invalid=False):
        info = f"{self.base}/.well-known/oauth-protected-resource/mcp/{self.sid}"
        challenge = f'Bearer resource_metadata="{info}", scope="mcp"'
        if invalid:
            challenge += ', error="invalid_token"'
        return JSONResponse(
            {
                "error": "invalid_token" if invalid else "unauthorized",
                "error_description": "Authentication required",
            },
            status_code=401,
            headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
        )

    async def handle(self, request, action):
        form_request = request.method == "POST" and action in ("token", "consent", "authorize")
        mime = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if form_request and mime != "application/x-www-form-urlencoded":
            return reject(415)
        if request.method == "GET":
            if action == "resource":
                return JSONResponse(
                    {
                        "resource": self.resource,
                        "authorization_servers": [self.issuer],
                        "scopes_supported": ["mcp"],
                        "bearer_methods_supported": ["header"],
                    }
                )
            if action == "metadata":
                return JSONResponse(self.metadata.model_dump(mode="json", exclude_none=True))
            if action == "authorize":
                return await self.authorizer.handle(request)
        if request.method in ("GET", "POST") and action == "consent":
            return await self.consent(request)
        if request.method == "POST":
            if action == "authorize":
                return await self.authorizer.handle(request)
            if action == "register":
                return await self.registration.handle(request)
            if action == "token":
                return await self.token(request)
        return Response(status_code=405)

    async def token(self, request):
        form = await request.form()
        if len(form.multi_items()) != len(form) or form.get("resource", self.resource) != self.resource:
            return reject()
        if form.get("grant_type") == "authorization_code" and not re.fullmatch(
            r"[A-Za-z0-9._~-]{43,128}", str(form.get("code_verifier", ""))
        ):
            return reject()
        # The SDK expects a client_id in the body even with HTTP Basic authentication.
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            from starlette.datastructures import FormData

            try:
                user, password = base64.b64decode(header[6:], validate=True).decode().split(":", 1)
            except ValueError:
                return reject()
            client_id = unquote(user)
            if form.get("client_id", client_id) != client_id or "client_secret" in form:
                return reject()
            fields = {**form, "client_id": client_id}
            # Manual setup has no DCR negotiation. Normalize Basic to the SDK's
            # POST validator for this client only. DCR keeps its registered method.
            if self.manual and self.manual.client_id == client_id:
                fields["client_secret"] = unquote(password)
            request._form = FormData(fields)
        return await self.token_handler.handle(request)
