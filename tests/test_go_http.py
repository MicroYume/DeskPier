"""Windows: exercise both bound MCP sockets without exposing a second ASGI listener."""
import asyncio
import json
import os
import socket
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from gateway import server
from gateway.config import ROOT, Service, Store
from gateway.runtime import Hub


@unittest.skipUnless(os.name == 'nt' and os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Windows Go HTTP')
class NativeFixture:
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        store = Store(self.cwd / 'settings.json', self.cwd / 'none.toml')
        store.settings.servers = {'probe': Service(
            command=sys._base_executable, cwd=tmp.name, adapter='standard', allowed_tools=['echo'],
            args=['-I', '-B', str(ROOT / 'tests/fixtures/stdio_probe.py')],
        )}
        self.hub = Hub(store, 'https://gateway.example.ts.net:8443')
        self.backend = self.hub.backends['probe']
        self.sockets = [server.bind(0) for _ in range(3)]
        for sock in self.sockets:
            self.addCleanup(sock.close)
        self.local, self.admin, self.edge = [f'http://127.0.0.1:{s.getsockname()[1]}' for s in self.sockets]
        self.client = httpx.AsyncClient(timeout=8, trust_env=False, verify=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        self.addAsyncCleanup(self.client.aclose)
        self.headers = {'Authorization': 'Bearer ' + self.backend.local_token,
                        'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        self.url = self.local + '/mcp/probe'

    async def start(self):
        ready = asyncio.Event()
        with patch.object(server, 'listener', wraps=server.listener) as listeners:
            self.task = asyncio.create_task(server.serve(self.hub, self.sockets, ready.set))
            self.addAsyncCleanup(self.stop)
            await asyncio.wait_for(ready.wait(), 6)
            self.assertEqual(listeners.call_count, 1, 'Only the admin socket should use uvicorn')
        self.process = self.hub.http_front.process
        self.assertIsNone(self.process.returncode)
        await self.backend.start()

    async def stop(self):
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 12)
        if hasattr(self, 'process'):
            self.assertIsNotNone(self.process.returncode)


class NativeHTTP(NativeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_shared_ports_cannot_reach_admin_or_mix_authorization(self):
        await self.start()
        cookies = {'Authorization': 'Bearer ' + self.hub.admin_token}
        for url in (self.local, self.edge):
            response = await self.client.post(url + '/api/state', headers=cookies, json={})
            self.assertEqual(response.status_code, 404)
        self.assertEqual((await self.client.post(self.admin + '/api/state', headers=cookies, json={})).status_code, 200)
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        for extra in ({'Host': 'example.invalid'}, {'Origin': 'null'}, {'X-Forwarded-Host': 'local'},
                      {'Forwarded': 'for=local'}, {'Tailscale-User-Login': 'private'}):
            r = await self.client.post(self.url, headers=self.headers | extra, json=body)
            self.assertEqual(r.status_code, 403)
        for name in ('Authorization', 'Origin'):
            headers = [*self.headers.items(), ('Origin', self.local), (name, 'private')]
            r = await self.client.post(self.url, headers=headers, json=body)
            self.assertIn(r.status_code, (401, 403))
        r = await self.client.post(self.edge + '/mcp/probe', headers=self.headers | {'Host': 'gateway.example.ts.net:8443'}, json=body)
        self.assertEqual(r.status_code, 404)
        r = await self.client.post(self.url, headers=self.headers, json=body)
        self.assertEqual([t['name'] for t in r.json()['result']['tools']], ['echo'])
        self.assertNotIn(self.backend.local_token, str(self.hub.events))

    async def test_chunked_body_large_reply_and_body_limit(self):
        await self.start()
        async def pieces(data):
            for offset in range(0, len(data), 8191):
                yield data[offset:offset+8191]
        data = {'tag': '测试🙂' * 25000, 'index': 2**53+1}
        payload = json.dumps({'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
                              'params': {'name': 'echo', 'arguments': data}}, ensure_ascii=False).encode()
        r = await self.client.post(self.url, headers=self.headers, content=pieces(payload))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['result']['structuredContent']['arguments'], data)
        for chunked in (True, False):
            oversized = b' ' * (1024 * 1024) + payload[:123]
            r = await self.client.post(self.url, headers=self.headers, content=pieces(oversized) if chunked else oversized)
            self.assertEqual(r.status_code, 413)
        self.assertEqual((self.cwd / 'events').read_text().splitlines().count('echo'), 1)

    async def test_native_tool_dispatch_once_preserves_ids_and_permissions(self):
        await self.start()
        # A native request still goes through the registered SDK handlers but
        # must not create a new stateless HTTP session for each tool call.
        with patch.object(StreamableHTTPSessionManager, 'handle_request', side_effect=AssertionError('fallback')):
            async def rpc(number, name=None, **args):
                payload = {'jsonrpc': '2.0', 'id': number, 'method': 'tools/call' if name else 'tools/list'}
                if name:
                    payload['params'] = {'name': name, 'arguments': args}
                r = await self.client.post(self.url, headers=self.headers, json=payload)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers['content-type'], 'application/json')
                self.assertEqual(int(r.headers['content-length']), len(r.content))
                self.assertEqual(r.json()['id'], number)
                self.assertEqual(r.json()['jsonrpc'], '2.0')
                return r.json()['result']

            self.assertEqual([t['name'] for t in (await rpc('目录🙂"\\'))['tools']], ['echo'])
            results = await asyncio.gather(*(rpc(7, 'echo', n=2**53+i, tag='测' * (50000 if i == 0 else 1))
                                             for i in range(8)))
            for index, result in enumerate(results):
                self.assertEqual(result['structuredContent']['arguments']['n'], 2**53+index)
                self.assertEqual(result['content'][1]['type'], 'image')
            self.assertTrue((await rpc(-1, 'blocked'))['isError'])
            self.backend.permissions(['blocked'])
            self.assertTrue((await rpc(2**53+1, 'echo'))['isError'])
            self.assertEqual([t['name'] for t in (await rpc(0))['tools']], ['blocked'])
            self.assertEqual((self.cwd / 'events').read_text().splitlines().count('echo'), 8)

    async def test_nonstandard_requests_still_use_protocol_validation(self):
        await self.start()
        payload = {'jsonrpc':'2.0', 'id':'hello', 'method':'tools/call', 'params':{'name':'echo', 'arguments':{}}}
        for extra, status in (({'Content-Type':'text/plain'}, 400), ({'Accept':'text/plain'}, 406),
                              ({'MCP-Protocol-Version':'unknown'}, 400), ({'Authorization':'Bearer wrong'}, 401)):
            response = await self.client.post(self.url, headers=self.headers | extra, json=payload)
            self.assertEqual(response.status_code, status)
        for raw in (b'{"id":0,', b'[]', b'null'):
            r = await self.client.post(self.url, headers=self.headers, content=raw)
            self.assertEqual(r.status_code, 400)
        self.assertNotIn('echo', (self.cwd / 'events').read_text().splitlines())
        payload['params']['_meta'] = {'progressToken':'request'}
        r = await self.client.post(self.url, headers=self.headers, json=payload)
        self.assertEqual(r.json()['id'], 'hello')
        self.assertFalse(r.json()['result']['isError'])
        self.assertEqual((self.cwd / 'events').read_text().splitlines().count('echo'), 1)

    async def test_missing_front_never_falls_back_or_announces_ready(self):
        ready = asyncio.Event()
        with patch('gateway.go_http.FRONT', self.cwd / 'missing.exe'):
            with self.assertRaisesRegex(RuntimeError, '监听'):
                await asyncio.wait_for(server.serve(self.hub, self.sockets, ready.set), 6)
        self.assertFalse(ready.is_set())
        self.assertFalse((self.cwd / 'events').exists())

    async def test_native_shutdown_revokes_and_releases_all_ports(self):
        await self.start()
        await self.backend.action('public', {'confirm': ['echo']})
        self.process.kill()
        await asyncio.wait_for(asyncio.shield(self.task), 10)
        self.assertIsNone(self.backend.grant)
        self.assertEqual(self.backend.state, 'stopped')
        self.assertTrue(all(s.fileno() == -1 for s in self.sockets))
        self.assertIsNotNone(self.process.returncode)

    async def test_early_denial_no_continue_or_body_wait(self):
        await self.start()
        for sock in self.sockets:
            with socket.socket() as other, self.assertRaises(OSError):
                other.bind(sock.getsockname())
        authenticated = f'Authorization: {self.headers["Authorization"]}\r\nExpect: 100-continue'
        for header, expected in (('Origin: null', 403), ('', 401), ('Expect: 100-continue', 401),
                                  (authenticated, 413)):
            addr = self.sockets[0].getsockname()
            reader, writer = await asyncio.open_connection(*addr)
            try:
                length = 1024 * 1024 + 1 if expected == 413 else 18
                head = f'POST /mcp/probe HTTP/1.1\r\nHost: 127.0.0.1:{addr[1]}\r\nContent-Length: {length}\r\n'
                writer.write((head + (header + '\r\n' if header else '') + '\r\n').encode())
                data = await asyncio.wait_for(reader.read(), 2)
                self.assertTrue(data.startswith(f'HTTP/1.1 {expected} '.encode()), data[:40])
                self.assertNotIn(b'100 Continue', data)
            finally:
                writer.close()

    async def test_incomplete_post_cannot_run_on_restarted_service(self):
        await self.start()
        waiting = asyncio.Event()
        resume = asyncio.Event()
        old = self.backend.mcp
        payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                              'params': {'name': 'echo', 'arguments': {}}}).encode()

        async def slow_body():
            yield payload[:3]
            async with asyncio.timeout(3):
                while not old._active_requests:
                    await asyncio.sleep(.01)
            waiting.set()
            await resume.wait()
            yield payload[3:]

        request = asyncio.create_task(self.client.post(self.url, headers=self.headers, content=slow_body()))
        try:
            await asyncio.wait_for(waiting.wait(), 4)
            await self.backend.action('restart', {})
            self.assertIsNot(old, self.backend.mcp)
        finally:
            resume.set()
            response = await asyncio.wait_for(request, 4)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('echo', (self.cwd / 'events').read_text().splitlines())
        self.assertEqual((await self.client.post(self.url, headers=self.headers, content=payload)).status_code, 200)
        self.assertEqual((self.cwd / 'events').read_text().splitlines().count('echo'), 1)

    async def test_disconnect_after_execution_never_replays_or_mixes_the_next_call(self):
        await self.start()
        events = self.cwd / 'events'
        payload = {'jsonrpc': '2.0', 'id': 'same-id', 'method': 'tools/call',
                   'params': {'name': 'echo', 'arguments': {'mode': 'hold', 'value': 'first'}}}
        data = json.dumps(payload).encode()
        addr = self.sockets[0].getsockname()
        _, writer = await asyncio.open_connection(*addr)
        try:
            writer.write((f'POST /mcp/probe HTTP/1.1\r\nHost: 127.0.0.1:{addr[1]}\r\n'
                          f'Authorization: {self.headers["Authorization"]}\r\nAccept: {self.headers["Accept"]}\r\n'
                          f'Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n').encode() + data)
            await writer.drain()
            async with asyncio.timeout(4):
                while 'echo' not in events.read_text().splitlines():
                    await asyncio.sleep(.01)
                writer.close()
                await writer.wait_closed()
                while not any(item.gone.is_set() for item in self.hub.http_front.active.values()):
                    await asyncio.sleep(.01)
        finally:
            writer.close()
            (self.cwd / 'release').touch()
        async with asyncio.timeout(4):
            while self.hub.http_front.active:
                await asyncio.sleep(.01)
        self.assertEqual(events.read_text().splitlines().count('echo'), 1)
        # A JSON-RPC identifier is per request, not an idempotency token.
        payload['params']['arguments'] = {'value': 'second'}
        response = await self.client.post(self.url, headers=self.headers, json=payload)
        self.assertEqual(response.json()['result']['structuredContent']['arguments'], {'value': 'second'})
        self.assertEqual(events.read_text().splitlines().count('echo'), 2)
        self.assertEqual(events.read_text().splitlines().count('started'), 1)

    async def test_backpressure_multiframe_and_disconnected_delivery(self):
        await self.start()
        front = self.hub.http_front
        payload = bytes(range(256)) * 10241
        waiting = asyncio.Event()
        disconnected = asyncio.Event()

        async def synthetic(scope, receive, send):
            body = await receive()
            if body.get('body') == b'wait':
                waiting.set()
                if (await receive())['type'] == 'http.disconnect':
                    disconnected.set()
                return
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'x-test', b'yes')]})
            await send({'type': 'http.response.body', 'body': payload, 'more_body': True})
            await send({'type': 'http.response.body', 'body': body['body']})

        front.apps[b'P'] = synthetic
        addr = self.sockets[2].getsockname()
        _, writer = await asyncio.open_connection(*addr)
        try:
            writer.write(b'POST /mcp/a HTTP/1.1\r\nHost: test.invalid\r\nContent-Length: 4\r\n\r\nwait')
            await asyncio.wait_for(waiting.wait(), 2)
            results = await asyncio.gather(*(self.client.post(self.edge + '/mcp/a', content=str(i).encode())
                                             for i in range(5)))
            for index, response in enumerate(results):
                self.assertEqual(response.headers.get('x-test'), 'yes')
                self.assertTrue(response.content == payload + str(index).encode())
        finally:
            writer.close()
        await asyncio.wait_for(disconnected.wait(), 2)

    async def test_exhausted_public_tasks_do_not_starve_local_or_admin(self):
        await self.start()
        front = self.hub.http_front
        release = asyncio.Event()
        # A disconnected client cannot release an ongoing non-idempotent operation.
        # Model that state without opening a large number of sockets.
        from gateway.go_http import Exchange
        async def held(item):
            await release.wait()
            front.active.pop(item.number, None)
        for n in range(64):
            item = Exchange(front, n + 10000, b'P')
            item.task = asyncio.create_task(held(item))
            front.active[item.number] = item
        try:
            r = await self.client.post(self.edge + '/mcp/a', content=b'')
            self.assertEqual(r.status_code, 503)
            body = {'jsonrpc': '2.0', 'id': 0, 'method': 'tools/list'}
            r = await self.client.post(self.url, headers=self.headers, json=body)
            self.assertEqual([t['name'] for t in r.json()['result']['tools']], ['echo'])
            auth = {'Authorization': 'Bearer ' + self.hub.admin_token}
            self.assertEqual((await self.client.post(self.admin + '/api/state', headers=auth, json={})).status_code, 200)
        finally:
            release.set()

    async def test_close_releases_incomplete_requests_and_waiters(self):
        await self.start()
        waiters = []
        try:
            for i in range(8):
                addr = self.sockets[0].getsockname()
                _, writer = await asyncio.open_connection(*addr)
                waiters.append(writer)
                writer.write((f'POST /mcp/probe HTTP/1.1\r\nHost: 127.0.0.1:{addr[1]}\r\n'
                              f'Authorization: {self.headers["Authorization"]}\r\nContent-Length: 200\r\n\r\n{{').encode())
            async with asyncio.timeout(2):
                while len(self.hub.http_front.active) < len(waiters):
                    await asyncio.sleep(.01)
            await self.stop()
            self.assertFalse(self.hub.http_front.active)
        finally:
            for writer in waiters:
                writer.close()
