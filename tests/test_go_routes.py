"""Public URL credentials: only a private pipe field may select a grant."""
import base64
import hashlib
import json
import os
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from gateway.go_http import GoHTTP

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc
else:
    from test_workspace_draft_mcp import WorkspaceRpc


@unittest.skipUnless(os.name == 'nt' and os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Windows Go HTTP')
class PublicRoutes(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.targets = []
        read = GoHTTP.read

        async def observe(front):
            op, n, raw = await read(front)
            if op in (b'P', b'L'):
                self.targets.append(json.loads(raw))
            return op, n, raw

        self.enterContext(patch.object(GoHTTP, 'read', observe))
        await super().asyncSetUp()

    async def test_bearer_fingerprint_cannot_cross_listeners_or_survive_revocation(self):
        await self.api('tools', allowed=['read_text', 'request_shell'])
        await self.api('public', confirm=self.backend.allowed())
        access = self.backend.grant.issue('test').access_token
        local = self.backend.local_token
        review = await self.api('full-review')
        full = (await self.api('full-start', confirm=review['confirm'], acknowledge=True))['value']

        async def try_key(public, credential, status, *, spoof=None, sdk=False):
            url = (self.edge + '/mcp/' + self.backend.public_id if public else self.local + '/mcp/' + self.sid)
            headers = {'Authorization': 'bEaReR ' + credential, 'Accept': 'application/json, text/event-stream'}
            if public:
                headers['Host'] = urlsplit(self.hub.base).netloc
            if spoof:
                headers['Deskpier-Bearer'] = hashlib.sha256(spoof.encode()).hexdigest()
            if sdk:
                headers['Mcp-Session-Id'] = 'synthetic'
            response = await self.client.post(url, headers=headers, json={'jsonrpc':'2.0','id':1,'method':'tools/list'})
            self.assertEqual(response.status_code, status)
            if status == 200:
                names = [t['name'] for t in response.json()['result']['tools']]
                if credential == full:
                    self.assertCountEqual(names, ['request_shell', 'request_status'])
                else:
                    self.assertIn('read_text', names)
            elif public:
                self.assertIn('invalid_token', response.headers['www-authenticate'])
            row = self.targets[-1]
            auth = [base64.b64decode(v) for k, v in row['headers'] if base64.b64decode(k) == b'authorization']
            self.assertTrue(auth == [b''], 'Authorization must be presence-only on the private pipe')
            self.assertEqual(base64.b64decode(row['bearer']), hashlib.sha256(credential.encode()).digest())

        await try_key(False, local, 200)
        await try_key(False, full, 200, sdk=True)
        await try_key(True, access, 200)
        await try_key(True, local, 401, spoof=access)
        await try_key(False, access, 401, spoof=full)
        await try_key(True, full, 401)
        await self.api('full-stop')
        await try_key(False, full, 401)
        fresh = self.backend.grant.issue('test').access_token
        await try_key(True, access, 401)
        await try_key(True, fresh, 200, sdk=True)
        await try_key(False, local, 200)

    def check_pipe(self, slug, key):
        rows = self.targets
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn(key.encode(), base64.b64decode(row['target']))
            self.assertNotIn(key, json.dumps(row))
        binding = rows[-1]['capability']
        self.assertEqual(binding['slug'], slug)
        self.assertEqual(base64.b64decode(binding['digest']), hashlib.sha256(key.encode()).digest())
        self.targets.clear()

    async def test_legacy_session_before_after_consent_and_disconnect(self):
        _, url, _ = await self.issue(tools=['read_text'], mode=None)
        key = url.rsplit('/', 1)[1]
        self.assertEqual((await self.call_at(url, 'read_text', path='hello.txt'))['text'], 'hello\r\n')
        self.check_pipe('session', key)
        await self.rpc('tools/list', url=url + '?q=1', status=404)
        await self.rpc('tools/list', url=url.replace('/session/', '/demo/'), status=404)
        await self.rpc('tools/list', url=url.replace('/session/', '/%73ession/'))
        self.check_pipe('session', key)
        self.backend.grant = None
        await self.rpc('tools/list', url=url, status=404)
        self.check_pipe('session', key)

    async def test_named_route_headers_do_not_select_grant(self):
        async def change(action, id=None, **data):
            rev = (await self.api('state'))['addresses']['revision']
            return await self.api('address', action=action, id=id, revision=rev, **data)

        await self.api('tools', allowed=['read_text'])
        review = await change('create', name='Demo', slug='my-app', workspaces=[self.sid],
                              services=[], skills=[], mode='ask', remember=False, policy='manual')
        item = await change('confirm', ticket=review['ticket'], acknowledge=True)
        path = urlsplit((await change('copy', id=item['id']))['value']).path
        key = path.rsplit('/', 1)[1]
        url = self.edge + path
        await self.rpc('tools/list', url=url + '?invalid', status=404)
        self.assertEqual((await self.call_at(url, 'list_workspaces'))['primary'], self.sid)
        self.check_pipe('my-app', key)
        host = {'Host': urlsplit(self.hub.base).netloc}
        spoofed = host | {'Deskpier-Capability': hashlib.sha256(key.encode()).hexdigest(),
                          'Deskpier-Slug': 'my-app'}
        for target, headers, status in (
            ('/my-app/' + secrets.token_urlsafe(32), spoofed, 404), ('/session/', spoofed, 404),
            ('/session/' + key, spoofed, 404), ('/my%252Dapp/' + key, host, 404),
            (path, {}, 404), (path, host | {'Authorization': 'Bearer private'}, 403),
            (path, host | {'Origin': 'null'}, 403), (path, host, 200),
        ):
            r = await self.client.head(self.edge + target, headers=headers)
            self.assertEqual(r.status_code, status)
        await change('reset', id=item['id'])
        await self.rpc('tools/list', url=url, status=404)
        self.assertNotIn(key, str(self.hub.events))
