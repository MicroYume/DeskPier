"""Independent native T/C/D dispatch checks against the original SDK path."""
import asyncio
import json
import secrets
import unittest
from unittest.mock import patch

from mcp import types
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError

from gateway.address_record import Address
from gateway.address_route import AddressRoute, resources
from gateway.go_http import Exchange
from gateway.runtime import caller, transport_receive

if __package__:
    from .test_go_http import NativeFixture
else:
    from test_go_http import NativeFixture


class GoHTTPDispatchTests(NativeFixture, unittest.IsolatedAsyncioTestCase):

    def events(self):
        path = self.cwd / 'events'
        return path.read_text('utf-8').splitlines() if path.exists() else []

    @staticmethod
    def packet(method, identifier='request', params=None):
        body = {'jsonrpc': '2.0', 'id': identifier, 'method': method}
        if params is not None:
            body['params'] = params
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    @staticmethod
    def response(status, headers, body):
        try:
            parsed = json.loads(body) if body else None
        except json.JSONDecodeError:
            parsed = body
        return status, headers, body, parsed

    async def sdk_raw(self, raw):
        """Run the same live manager without the Go native ASGI extension."""
        messages = []
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type': 'http.request', 'body': raw, 'more_body': False}
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        headers = [
            (b'host', self.local.removeprefix('http://').encode('ascii')),
            (b'authorization', self.headers['Authorization'].encode('ascii')),
            (b'accept', b'application/json, text/event-stream'),
            (b'content-type', b'application/json'),
            (b'content-length', str(len(raw)).encode('ascii')),
        ]
        scope = {
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
            'http_version': '1.1', 'scheme': 'http', 'method': 'POST',
            'server': ('127.0.0.1', self.sockets[0].getsockname()[1]),
            'client': ('127.0.0.1', 12345), 'root_path': '',
            'path': '/mcp/probe', 'raw_path': b'/mcp/probe', 'query_string': b'',
            'state': {}, 'headers': headers, 'extensions': {},
        }
        auth = caller.set((False, self.backend.local_token))
        stream = transport_receive.set(receive)
        try:
            await asyncio.wait_for(self.backend.mcp.handle_request(scope, receive, send), 6)
        finally:
            transport_receive.reset(stream)
            caller.reset(auth)
        start = next(message for message in messages if message['type'] == 'http.response.start')
        body = b''.join(message.get('body', b'') for message in messages if message['type'] == 'http.response.body')
        response_headers = {key.decode('latin-1').lower(): value.decode('latin-1')
                            for key, value in start.get('headers', [])}
        return self.response(start['status'], response_headers, body)

    async def native_raw(self, raw, *, url=None, headers=None):
        response = await self.client.post(url or self.url, headers=headers or self.headers, content=raw)
        return self.response(response.status_code, response.headers, response.content)

    async def compare_with_sdk(self, raw, *, executes=False):
        before = self.events().count('echo')
        expected = await self.sdk_raw(raw)
        middle = self.events().count('echo')
        actual = await self.native_raw(raw)
        after = self.events().count('echo')
        self.assertEqual(middle - before, int(executes), 'SDK reference execution count')
        self.assertEqual(after - middle, int(executes), 'native request was dropped or executed more than once')
        self.assertEqual(actual[0], expected[0])
        self.assertEqual(actual[3], expected[3])
        self.assertEqual(actual[1].get('content-type'), expected[1].get('content-type'))
        if actual[0] == 200:
            self.assertEqual(int(actual[1]['content-length']), len(actual[2]))
        return expected, actual

    async def test_native_results_errors_and_large_integers_match_sdk(self):
        await self.start()
        cases = [
            ('list-large-id', self.packet('tools/list', 2**63 - 1), False),
            ('call-large-integers', self.packet('tools/call', '目录🙂"\\', {
                'name': 'echo', 'arguments': {'n': 2**63 - 1, 's': '第一行\n🛠'},
            }), True),
            ('call-omitted-arguments', self.packet('tools/call', -1, {'name': 'echo'}), True),
            ('denied-tool-result', self.packet('tools/call', 0, {'name': 'blocked', 'arguments': {}}), False),
            ('upstream-error-result', self.packet('tools/call', 2**53 + 1, {
                'name': 'echo', 'arguments': {'mode': 'error'},
            }), True),
        ]
        for label, raw, executes in cases:
            with self.subTest(label=label):
                _, actual = await self.compare_with_sdk(raw, executes=executes)
                self.assertEqual(actual[3]['id'], json.loads(raw)['id'])

    async def test_classification_fallback_matches_sdk_without_duplicate_execution(self):
        await self.start()
        cases = [
            ('id-above-native-int64', self.packet('tools/call', 2**63, {
                'name': 'echo', 'arguments': {'request': 'fallback-big-id'},
            }), True),
            ('null-list-params', b'{"jsonrpc":"2.0","id":"null-params","method":"tools/list","params":null}', False),
            ('null-arguments', self.packet('tools/call', 'null-arguments', {
                'name': 'echo', 'arguments': None,
            }), True),
            ('invalid-arguments', self.packet('tools/call', 'invalid-arguments', {
                'name': 'echo', 'arguments': [],
            }), False),
        ]
        for label, raw, executes in cases:
            with self.subTest(label=label):
                await self.compare_with_sdk(raw, executes=executes)

    async def test_native_auth_and_inflight_revocation_never_replay(self):
        await self.start()
        raw = self.packet('tools/call', 'unauthorized', {'name': 'echo', 'arguments': {}})
        with patch.object(Exchange, 'dispatch_tools', side_effect=AssertionError('authorization bypass')):
            response = await self.client.post(self.url, headers=self.headers | {'Authorization': 'Bearer wrong'}, content=raw)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(self.events().count('echo'), 0)

        with patch.object(StreamableHTTPSessionManager, 'handle_request', side_effect=AssertionError('SDK retry')) as fallback:
            holding_raw = self.packet('tools/call', 'hold-once', {
                'name': 'echo', 'arguments': {'mode': 'hold', 'request': 'hold-once'},
            })
            holding = asyncio.create_task(self.client.post(self.url, headers=self.headers, content=holding_raw))
            try:
                async with asyncio.timeout(5):
                    while self.events().count('echo') != 1:
                        await asyncio.sleep(.01)
                self.backend.permissions([])
                self.backend.permissions(['echo'])
            finally:
                (self.cwd / 'release').touch(exist_ok=True)
            revoked = await asyncio.wait_for(holding, 6)
            self.assertEqual(revoked.status_code, 200)
            self.assertTrue(revoked.json()['result']['isError'])
            self.assertEqual(self.events().count('echo'), 1)

            accepted = await self.native_raw(self.packet('tools/call', 'after-revoke', {
                'name': 'echo', 'arguments': {'request': 'explicit-new-call'},
            }))
            self.assertFalse(accepted[3]['result']['isError'])
            self.assertEqual(self.events().count('echo'), 2)
            fallback.assert_not_called()

    async def test_named_address_native_dispatch_and_revocation(self):
        await self.start()
        item = Address.parse({
            'name': '合成地址', 'slug': 'dispatch', 'key': secrets.token_urlsafe(32),
            'workspaces': [], 'services': ['probe'], 'skills': [], 'mode': 'ask',
            'remember': False, 'policy': 'manual',
        }, base=self.hub.base)
        approved, workspaces, services, skills = resources(self.hub, item, reviewing=True)
        self.hub.addresses.active[item.id] = AddressRoute(
            self.hub.addresses, approved, workspaces, services, skills,
        )
        self.addCleanup(self.hub.addresses.drop, item.id)
        url = f'{self.edge}/{item.slug}/{item.key}'
        headers = {
            'Host': 'gateway.example.ts.net:8443', 'Accept': 'application/json, text/event-stream',
            'Content-Type': 'application/json',
        }
        with patch.object(StreamableHTTPSessionManager, 'handle_request', side_effect=AssertionError('SDK retry')) as fallback:
            listed = await self.native_raw(self.packet('tools/list', 'address-list'), url=url, headers=headers)
            self.assertEqual(listed[0], 200)
            names = [tool['name'] for tool in listed[3]['result']['tools']]
            self.assertEqual(len(names), 1)
            called = await self.native_raw(self.packet('tools/call', 2**53 + 1, {
                'name': names[0], 'arguments': {'n': 2**53 + 1},
            }), url=url, headers=headers)
            self.assertEqual(called[0], 200)
            self.assertEqual(called[3]['result']['structuredContent']['arguments']['n'], 2**53 + 1)
            self.assertEqual(self.events().count('echo'), 1)
            fallback.assert_not_called()

        self.hub.addresses.drop(item.id)
        rejected = await self.client.post(url, headers=headers, content=self.packet('tools/call', 'revoked-address', {
            'name': names[0], 'arguments': {},
        }))
        self.assertEqual(rejected.status_code, 404)
        self.assertEqual(self.events().count('echo'), 1)

    async def test_handler_exception_matches_sdk_without_replaying_side_effects(self):
        await self.start()
        handlers = self.backend.mcp.app.request_handlers
        original = handlers[types.CallToolRequest]
        calls = 0

        async def failing_handler(request):
            nonlocal calls
            calls += 1
            await original(request)  # Complete the synthetic side effect before failing.
            raise McpError(types.ErrorData(code=-32001, message='synthetic protocol failure'))

        raw = self.packet('tools/call', 'exception-once', {
            'name': 'echo', 'arguments': {'request': 'exception-once'},
        })
        with patch.dict(handlers, {types.CallToolRequest: failing_handler}):
            expected = await self.sdk_raw(raw)
            self.assertEqual(calls, 1)
            self.assertEqual(self.events().count('echo'), 1)
            self.assertEqual(expected[0], 200)
            self.assertEqual(expected[3]['error']['code'], -32001)
            with patch.object(StreamableHTTPSessionManager, 'handle_request', side_effect=AssertionError('SDK retry')) as fallback:
                actual = await self.native_raw(raw)
                fallback.assert_not_called()
            self.assertEqual(calls, 2, 'native exception retried an already executed handler')
            self.assertEqual(self.events().count('echo'), 2, 'native exception replayed the tool')
            self.assertEqual((actual[0], actual[3]), (expected[0], expected[3]))

    async def test_internal_failure_uses_rpc_error_without_private_message(self):
        await self.start()
        handlers = self.backend.mcp.app.request_handlers

        async def broken(request):
            raise RuntimeError('private details')

        with patch.dict(handlers, {types.ListToolsRequest: broken}):
            status, _, raw, body = await self.native_raw(self.packet('tools/list', 2**53 + 1))
        self.assertEqual(status, 200)
        self.assertEqual(body['id'], 2**53 + 1)
        self.assertEqual(body['error']['code'], types.INTERNAL_ERROR)
        self.assertNotIn(b'private details', raw)


if __name__ == '__main__':
    unittest.main()
