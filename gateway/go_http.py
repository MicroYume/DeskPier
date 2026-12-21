"""Two Go HTTP listeners and an inherited pipe. Policy and the admin socket stay here."""

import asyncio
import base64
import json
import os
import struct
import subprocess
from urllib.parse import unquote_to_bytes

from mcp import types
from mcp.shared.exceptions import McpError
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from starlette.responses import Response

from .config import LOOPBACK, ROOT

FRONT = ROOT / '.tmp' / 'go-dev' / 'deskpier-http.exe'
HEADER = struct.Struct('!cQI')  # opcode, single-use request id, byte length
CHUNK = 128 * 1024


def scope_for(raw, port, exchange):
    info = json.loads(raw)
    path, _, query = base64.b64decode(info['target']).partition(b'?')
    headers = [(base64.b64decode(k), base64.b64decode(v)) for k, v in info['headers']]
    version = dict(headers).get(b'mcp-protocol-version')
    extensions = {}
    if 'bearer' in info:
        fingerprint = base64.b64decode(info['bearer'], validate=True)
        if (len(fingerprint) != 32 or not unquote_to_bytes(path).startswith(b'/mcp/')
                or [v for k, v in headers if k == b'authorization'] != [b'']):
            raise ValueError('Unexpected bearer binding')
        extensions['deskpier.bearer'] = fingerprint
    if binding := info.get('capability'):
        fingerprint = base64.b64decode(binding['digest'], validate=True)
        if exchange.side != b'P' or path != b'/session/' or query or len(fingerprint) != 32:
            raise ValueError('Unexpected URL binding')
        extensions['deskpier.capability'] = (binding['slug'], fingerprint)
    if info.get('tools') and (version is None or version.decode('latin-1') in SUPPORTED_PROTOCOL_VERSIONS):
        extensions['deskpier.tools'] = exchange.dispatch_tools
    return {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
        'http_version': info['protocol'], 'scheme': 'http', 'method': info['method'],
        'server': (LOOPBACK, port), 'client': (LOOPBACK, info['port']),
        'root_path': '', 'path': unquote_to_bytes(path).decode('utf-8', 'replace'), 'raw_path': path,
        'query_string': query, 'state': {},
        'headers': headers, 'extensions': extensions,
    }


class Exchange:
    """One stateless request; watch disconnects even during long approval waits."""

    def __init__(self, front, number, side):
        self.front = front
        self.number = number
        self.side = side
        self.ready = asyncio.Event()
        self.credit = asyncio.Event()
        self.gone = asyncio.Event()
        self.read = self.finished = False
        self.body = b''
        self.kind = None
        self.result = False

    def signal(self, op, data):
        if op in (b'B', b'C', b'D'):
            self.kind = op
            self.body = data
            self.ready.set()
        elif op == b'A':
            self.credit.set()
        elif op == b'X':
            self.gone.set()
            self.ready.set()
            self.credit.set()
        else:
            raise ConnectionError

    async def dispatch_tools(self, manager, scope, receive, send):
        """Called only by the authorized MCP endpoint, inside its drain boundary."""
        # Inactive links wrap receive for passive handshake diagnostics. Keep
        # that flow entirely on the SDK, including its discovery side effects.
        if receive != self.receive or self.read:
            return False
        await self.front.write(b'T', self.number)
        await self.ready.wait()
        if self.gone.is_set():
            return True
        # A partial upload can outlive drain() and the service it addressed.
        # A new run has its own manager even if its local token is unchanged.
        if manager._task_group is None:
            await Response(status_code=503)(scope, receive, send)
            return True
        server = manager.app
        expected = {b'D': types.ListToolsRequest, b'C': types.CallToolRequest}.get(self.kind)
        if expected is None:
            return False  # receive() will deliver the original bytes once
        try:
            rpc = types.JSONRPCRequest.model_validate(json.loads(self.body))
            req = types.ClientRequest.model_validate(
                rpc.model_dump(by_alias=True, mode='json', exclude_none=True)).root
        except (ValueError, RecursionError):
            return False
        if not isinstance(req, expected) or expected not in server.request_handlers:
            return False

        # No compatibility retry after this point: the call may write to disk.
        self.read, self.body = True, b''
        try:
            result = await server.request_handlers[expected](req)
            raw = result.model_dump_json(by_alias=True, exclude_none=True).encode('utf-8')
            self.result = True  # Go wraps a successful result with the original request id.
        except Exception as exc:  # Never retry or expose an unexpected exception to the caller.
            error = exc.error if isinstance(exc, McpError) else types.ErrorData(
                code=types.INTERNAL_ERROR, message='Internal error')
            response = types.JSONRPCError(jsonrpc='2.0', id=rpc.id, error=error)
            raw = response.model_dump_json(by_alias=True, exclude_none=True).encode('utf-8')
        await Response(raw, media_type='application/json')(scope, receive, send)
        return True

    async def receive(self):
        if not self.read and not self.gone.is_set():
            self.read = True
            if not self.ready.is_set():
                await self.front.write(b'R', self.number)
                await self.ready.wait()
            if not self.gone.is_set():
                data, self.body = self.body, b''
                return {'type': 'http.request', 'body': data, 'more_body': False}
        await self.gone.wait()
        return {'type': 'http.disconnect'}

    async def send(self, message):
        if self.gone.is_set() or self.finished:
            return
        if message['type'] == 'http.response.start':
            headers = [[base64.b64encode(x).decode('ascii') for x in pair] for pair in message.get('headers', [])]
            raw = json.dumps({'status': message['status'], 'headers': headers, 'result': self.result}).encode('ascii')
            await self.front.write(b'S', self.number, raw)
            return
        if message['type'] != 'http.response.body':
            raise ValueError('Unexpected response')
        data = message.get('body', b'')
        for i in range(0, max(1, len(data)), CHUNK):
            if self.gone.is_set():
                return
            last = i + CHUNK >= len(data) and not message.get('more_body', False)
            self.credit.clear()
            await self.front.write(b'E' if last else b'B', self.number, data[i:i+CHUNK])
            if last:
                self.finished = True
                self.gone.set()
            else:
                await self.credit.wait()

    async def run(self, app, raw, port):
        try:
            scope = scope_for(raw, port, self)
            del raw
            await app(scope, self.receive, self.send)
        except Exception:  # noqa: BLE001 - no request paths, credentials or ASGI exceptions in diagnostics
            pass
        finally:
            self.front.active.pop(self.number, None)
            if not self.finished and not self.gone.is_set():
                try:
                    await self.front.write(b'X', self.number)
                except (OSError, RuntimeError):
                    pass


class GoHTTP:
    def __init__(self, local, public):
        self.apps = {b'L': local, b'P': public}
        self.ports = {}
        self.active = {}
        self.process = None
        self.reader = None
        self.closing = False

    async def write(self, op, number, data=b''):
        if self.closing or len(data) > 2 << 20:
            raise ConnectionError
        # One synchronous write before yielding keeps concurrent frames intact.
        self.process.stdin.write(HEADER.pack(op, number, len(data)) + data)
        await self.process.stdin.drain()

    async def read(self):
        reader = self.process.stdout
        op, number, length = HEADER.unpack(await reader.readexactly(HEADER.size))
        if length > 2 << 20:
            raise ConnectionError
        return op, number, await reader.readexactly(length)

    async def start(self, local, public):
        try:
            env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP') if k in os.environ}
            self.process = await asyncio.create_subprocess_exec(
                str(FRONT), cwd=ROOT, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            async with asyncio.timeout(5):
                for side, sock in ((b'L', local), (b'P', public)):
                    sock.listen(64)
                    self.ports[side] = sock.getsockname()[1]
                    await self.write(side, self.ports[side], sock.share(self.process.pid))
                if await self.read() != (b'Y', 0, b''):
                    raise ConnectionError
                self.reader = asyncio.create_task(self.serve())
        except (OSError, EOFError, ValueError) as exc:
            raise RuntimeError('Go HTTP 监听启动失败，请重新编译或使用原入口。') from exc

    async def serve(self):
        try:
            while True:
                op, number, data = await self.read()
                if op in self.apps:
                    if self.closing:
                        return
                    if number in self.active or not number:
                        raise ConnectionError
                    if sum(x.side == op for x in self.active.values()) >= 64:
                        await self.write(b'F', number)
                        continue
                    item = self.active[number] = Exchange(self, number, op)
                    item.task = asyncio.create_task(item.run(self.apps[op], data, self.ports[op]))
                elif number in self.active:
                    self.active[number].signal(op, data)
                del data
        except (OSError, EOFError):
            pass  # The supervisor disconnects all grants on any listener exit.
        finally:
            for item in self.active.values():
                item.signal(b'X', b'')

    async def close(self):
        self.closing = True
        if not self.process:
            return
        self.process.stdin.close()
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        for item in self.active.values():
            item.signal(b'X', b'')

        # On a partial startup or protocol error the normal reader has already
        # stopped. Windows subprocess.wait also waits for a full pipe to drain.
        async def discard():
            try:
                while await self.process.stdout.read(CHUNK):
                    pass
            except OSError:
                pass

        drain = asyncio.create_task(discard())
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            if self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
            await self.process.wait()
        finally:
            await drain
        if self.active:
            _, pending = await asyncio.wait([item.task for item in self.active.values()], timeout=3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
