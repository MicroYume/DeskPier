"""Real loopback MCP tests for explicitly selected, per-link workspace drafts."""

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from gateway.config import Store
from gateway.runtime import Hub, caller
from gateway.server import bind, serve
from gateway.workspace.draft import Draft
from tools.workspace_chain import build_sample


def temporary(case):
    folder = tempfile.TemporaryDirectory(prefix="gateway-draft-mcp-")
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


class WorkspaceRpc:
    async def expand_workspace(self, page):
        row = page.locator(f'article[data-sid="{self.sid}"] button.row')
        if await row.get_attribute('aria-expanded') != 'true':
            await row.click()

    async def asyncSetUp(self):
        self.root = temporary(self)
        self.original = b"hello\r\n"
        (self.root / "hello.txt").write_bytes(self.original)
        self.store = Store(temporary(self) / "servers.json")
        self.store.settings.servers["demo"].enabled = False
        self.hub = Hub(self.store, "https://gateway.example.ts.net:8443")
        socks = [bind(0) for _ in range(3)]
        self.local = f"http://127.0.0.1:{socks[0].getsockname()[1]}"
        self.panel = f"http://127.0.0.1:{socks[1].getsockname()[1]}"
        self.edge = f"http://127.0.0.1:{socks[2].getsockname()[1]}"
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, socks, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)
        self.sid = (await self.api("add-folder", sid="", path=str(self.root)))["id"]

    async def asyncTearDown(self):
        await self.client.aclose()
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 20)

    @property
    def backend(self):
        return self.hub.backends[self.sid]

    async def api(self, operation, *, status=200, sid=None, **params):
        response = await self.client.post(
            self.panel + "/api/" + operation,
            json={"id": sid or getattr(self, "sid", ""), **params},
            headers={"Authorization": "Bearer " + self.hub.admin_token},
        )
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def rpc(self, method, params=None, *, url=None, local=False, status=200):
        headers = {"Accept": "application/json, text/event-stream"}
        if local:
            url = self.local + "/mcp/" + self.sid
            headers["Authorization"] = "Bearer " + self.backend.local_token
        else:
            headers["Host"] = "gateway.example.ts.net:8443"
        response = await self.client.post(
            url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )
        self.assertEqual(response.status_code, status, response.text[:300])
        if status != 200:
            return None
        return response.json()["result"]

    async def list_at(self, url):
        return (await self.rpc("tools/list", url=url))["tools"]

    async def call_at(self, url, name, **arguments):
        result = await self.rpc(
            "tools/call",
            {"name": name, "arguments": arguments},
            url=url,
        )
        text = result["content"][0]["text"]
        if result.get("isError"):
            return {"error": text}
        return json.loads(text)

    async def issue(self, *, mode="draft", duration=15, tools=None, approve=True, advanced=False):
        allowed = tools or ["read_text", "write_text", "edit_text"]
        await self.api("tools", allowed=allowed)
        await self.api("public", confirm=self.backend.allowed())
        actual = self.backend.workspace_link_tools()
        confirmed = (
            self.backend.workspace_link_tools(draft=True, advanced=advanced)
            if mode == "draft"
            else self.backend.workspace_link_tools(hybrid=True)
            if mode == "hybrid"
            else actual
        )
        extra = {"advanced": True} if advanced else {}
        if mode is not None:
            issued = await self.api("workspace-link", confirm=confirmed, mode=mode, **extra)
        else:
            issued = await self.api("workspace-link", confirm=actual)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        if approve:
            listed = await self.list_at(url)
            self.assertEqual([tool["name"] for tool in listed], confirmed)
            await self.api(
                "workspace-approve",
                nonce=issued["nonce"],
                confirm=confirmed,
                duration=duration,
                **({} if mode is None else {"mode": mode}),
                **extra,
            )
        return issued, url, actual


@unittest.skipUnless(sys.platform == "win32", "Windows workspace")
class DraftMcpTests(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def test_log_to_real_project_fix_and_test_then_undo(self):
        (self.root / 'tests').mkdir()
        (self.root / 'pyproject.toml').touch()
        (self.root / 'service.log').write_bytes(b'init\n' * 260000 + b'ERROR timeout=0 handler.py\n')
        (self.root / 'handler.py').write_bytes(b'timeout = 0\n')
        (self.root / 'tests' / 'test_timeout.py').write_bytes(
            b'import unittest, handler\nclass Timeout(unittest.TestCase):\n'
            b' def test_timeout(self): self.assertEqual(handler.timeout, 30)\n')
        tools = [n for n in self.backend.tools if n != 'request_tests']
        issued, url, _ = await self.issue(mode='hybrid', tools=tools)
        names = [tool['name'] for tool in await self.list_at(url)]
        self.assertEqual(len(names), 22)
        self.assertCountEqual(names, [*tools, 'draft_status', 'draft_batch'])
        self.assertEqual((await self.call_at(url, 'find_files', kind='project'))['items'][0]['project_root'], '.')
        path = (await self.call_at(url, 'find_files', kind='log'))['items'][0]['path']
        report = await self.call_at(url, 'read_log', path=path, query='ERROR')
        target = report['lines'][report['match_index']].split()[-1]
        old = (await self.call_at(url, 'read_text', path=target))['text'].strip()
        change = await self.call_at(url, 'edit_text', path=target, find=old,
                                    replacement='timeout = 30', expected_revision=0)
        self.assertEqual(change['status'], 'drafted')

        async def run_tests():
            key, confirm = await self.job_request(url)
            await self.api('approve', request_id=key, confirm=confirm)
            return (await self.job_result(url, key))['exit_code']

        self.assertEqual(await run_tests(), 1, 'unapplied draft must not affect the real tests')
        await self.call_at(url, 'task_checkpoint', note='待批准', expected_revision=0)
        preview = await self.api('draft-preview', nonce=issued['nonce'])
        applied = await self.api('draft-apply', nonce=issued['nonce'], confirm=preview['confirm'])
        self.assertEqual(await run_tests(), 0, 'tests must import the module in project root')
        self.assertEqual((await self.call_at(url, 'task_checkpoint'))['test_job']['exit_code'], 0)
        history = await self.api('history-preview', request_id=applied['request_id'])
        await self.api('undo', request_id=applied['request_id'], confirm=history['confirm'])
        self.assertEqual((self.root / target).read_bytes(), b'timeout = 0\n')
        self.assertEqual(await run_tests(), 1)

    async def test_diagnostic_chain_and_checkpoint_survive_client_change_only(self):
        folder = self.root / 'AstrBot'
        folder.mkdir()
        (folder / 'pyproject.toml').touch()
        (folder / 'handler.py').write_bytes(b'timeout = 0\n')
        (folder / 'main.log').write_bytes(b'info\n' * 300000 + b'ERROR handler.py:1\nZero timeout\n')
        tools = ['read_text', 'edit_text', 'write_text', 'find_files', 'read_log', 'task_checkpoint']
        self.assertEqual(len(self.backend.allowed()), 4)
        issued, url, _ = await self.issue(mode='hybrid', tools=tools)
        listing = {t['name']: t for t in await self.list_at(url)}
        self.assertEqual(set(listing), set(tools) | {'draft_batch', 'draft_status'})
        self.assertTrue(listing['read_log']['annotations']['readOnlyHint'])
        self.assertFalse(listing['task_checkpoint']['annotations']['readOnlyHint'])
        project = await self.call_at(url, 'find_files', kind='project', query='astrbot')
        base = project['items'][0]['project_root']
        self.assertEqual(base, 'AstrBot')
        logs = await self.call_at(url, 'find_files', kind='log', path=base, limit=1)
        log = logs['items'][0]['path']
        error = await self.call_at(url, 'read_log', path=log, query='error', context=1)
        self.assertEqual(error['lines'], ['info', 'ERROR handler.py:1', 'Zero timeout'])
        code = base + '/' + error['lines'][1].split(' ')[1].split(':')[0]
        proposed = await self.call_at(url, 'edit_text', path=code, find='timeout = 0',
                                      replacement='timeout = 30', expected_revision=0)
        self.assertEqual(proposed['status'], 'drafted')
        note = '已定位 handler.py 超时。下一步核实草稿与测试。'
        saved = await self.call_at(url, 'task_checkpoint', note=note, expected_revision=0)
        self.assertEqual(saved['revision'], 1)
        self.assertNotIn(note, str(await self.api('state')) + self.store.path.read_text('utf8'))
        await self.client.aclose()
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)
        self.assertEqual((await self.call_at(url, 'task_checkpoint'))['note'], note)
        self.assertEqual((await self.call_at(url, 'draft_status'))['revision'], 1)
        self.assertEqual((await self.call_at(url, 'read_text', path=code))['text'], 'timeout = 30\n')
        self.assertEqual((self.root / code).read_text('utf8'), 'timeout = 0\n')
        local = await self.rpc('tools/call', {'name': 'task_checkpoint', 'arguments': {}}, local=True)
        self.assertIsNone(json.loads(local['content'][0]['text'])['note'])
        for args in ({'note': 'stale', 'expected_revision': 0}, {'note': 'stale'},
                     {'expected_revision': 1}, {'note': 'stale', 'expected_revision': True}):
            self.assertIn('error', await self.call_at(url, 'task_checkpoint', **args))
        self.assertEqual((await self.call_at(url, 'task_checkpoint'))['note'], note)
        await self.api('workspace-revoke', nonce=issued['nonce'])
        _, new, _ = await self.issue(mode='standard', tools=tools)
        self.assertIsNone((await self.call_at(new, 'task_checkpoint'))['note'])
        self.assertEqual((await self.call_at(new, 'read_log', path=log, lines=1))['lines'], ['Zero timeout'])

    async def test_diagnostics_are_opt_in_and_strict(self):
        _, url, _ = await self.issue(mode='standard', tools=['read_text'])
        self.assertIn('error', await self.call_at(url, 'read_log', path='hello.txt'))
        self.assertIn('error', await self.call_at(url, 'find_files'))
        _, url, _ = await self.issue(mode='standard', tools=['find_files', 'read_log'])
        for args in ({'limit': False}, {'limit': 101}, {'kind': 'exe'}, {'hidden': True}):
            self.assertIn('error', await self.call_at(url, 'find_files', **args))
        for args in ({'before': -1}, {'before': 0}, {'lines': 201}, {'lines': True},
                     {'query': ''}, {'context': 2}, {'query': 'x', 'lines': 2}, {'cmd': 'x'}):
            self.assertIn('error', await self.call_at(url, 'read_log', path='hello.txt', **args))
        self.assertIn('error', await self.call_at(url, 'task_checkpoint'))
        self.assertIn('error', await self.call_at(url, 'read_text', path='hello.txt'))
        _, url, _ = await self.issue(mode='draft', advanced=True,
                                     tools=['read_text', 'write_text', 'edit_text', 'find_files', 'read_log'])
        self.assertNotIn('read_log', [t['name'] for t in await self.list_at(url)])

    async def test_tool_check_requires_separate_approval_and_never_accepts_shell_input(self):
        tools = ['read_text', 'write_text', 'edit_text', 'request_tool_check', 'request_tests']
        issued, url, _ = await self.issue(mode='hybrid', tools=tools)
        listing = {t['name']: t for t in await self.list_at(url)}
        self.assertNotIn('request_tests', listing)
        self.assertIn('request_status', listing)
        self.assertEqual(listing['request_tool_check']['inputSchema']['properties'], {})
        with patch('gateway.workspace.toolcheck.check_tools', return_value={'tools': {'git': True}}) as check:
            self.assertIn('error', await self.call_at(url, 'request_tool_check', command='x'))
            key = (await self.call_at(url, 'request_tool_check'))['request_id']
            self.assertEqual((await self.call_at(url, 'request_status', request_id=key))['status'], 'pending')
            review = await self.api('review', request_id=key)
            self.assertIn('-NoProfile', review['diff'])
            await self.api('approve', request_id=key, confirm='invalid', status=409)
            await self.api('reject', request_id=key)
            self.assertEqual((await self.call_at(url, 'request_status', request_id=key))['status'], 'rejected')
            check.assert_not_called()
            key = (await self.call_at(url, 'request_tool_check'))['request_id']
            review = await self.api('review', request_id=key)
            await self.api('approve', request_id=key, confirm=review['confirm'])
            check.assert_called_once_with()
            self.assertEqual(await self.call_at(url, 'request_status', request_id=key),
                             {'status': 'completed', 'tools': {'git': True}})
            await self.api('approve', request_id=key, confirm=review['confirm'], status=409)
            self.assertFalse(self.backend.workspace.journal.entries)
            stale = (await self.call_at(url, 'request_tool_check'))['request_id']
            review = await self.api('review', request_id=stale)
            await self.api('workspace-revoke', nonce=issued['nonce'])
            await self.api('approve', request_id=stale, confirm=review['confirm'], status=409)
            check.assert_called_once_with()

    async def test_approved_tool_check_runs_fixed_probe_and_shares_only_booleans(self):
        from gateway.workspace import toolcheck

        tools = ['read_text', 'request_tool_check']
        _, url, _ = await self.issue(mode='standard', tools=tools)
        binaries = temporary(self)
        marker = binaries / 'executed.txt'
        (binaries / 'npm.cmd').write_text(f'@echo off\r\necho executed>"{marker}"\r\n', 'utf8')
        (binaries / 'python.exe').write_text('never run', 'utf8')
        key = (await self.call_at(url, 'request_tool_check'))['request_id']
        review = await self.api('review', request_id=key)
        self.assertEqual(review['diff'], toolcheck.preview())
        with patch.dict(os.environ, {'PATH': str(binaries)}):
            await self.api('approve', request_id=key, confirm=review['confirm'])
        status = await self.call_at(url, 'request_status', request_id=key)
        self.assertEqual(status, {'status': 'completed', 'tools': {
            'python': True, 'node': False, 'npm': True, 'git': False, 'pwsh': False, 'uv': False,
        }})
        self.assertTrue(all(type(value) is bool for value in status['tools'].values()))
        self.assertFalse(marker.exists())
        self.assertNotIn(str(binaries), str(self.hub.events))

    async def test_external_log_directory_is_link_scoped_and_revocable(self):
        external = temporary(self)
        (external / 'app.log').write_bytes(b'ERROR in worker\n')
        (external / 'secret.txt').write_bytes(b'private')
        (external / 'private.log').write_bytes(b'private')
        (external / '.mcpignore').write_text('private.log')
        issued, url, _ = await self.issue(mode='standard', tools=['find_files', 'read_log'])
        nonce = issued['nonce']
        self.assertIn('error', await self.call_at(url, 'find_files', scope='logs'))
        for path in (self.root, self.root.parent, self.root / 'unknown'):
            await self.api('attach-logs', nonce=nonce, path=str(path), status=409)
        await self.api('attach-logs', nonce='wrong', path=str(external), status=409)
        await self.api('attach-logs', nonce=nonce, path=str(external))
        await self.api('attach-logs', nonce=nonce, path=str(external), status=409)
        logs = await self.call_at(url, 'find_files', scope='logs')
        self.assertEqual([item['path'] for item in logs['items']], ['app.log'])
        self.assertNotIn('scanned', logs)
        self.assertNotIn(str(external), str(logs))
        self.assertNotIn(str(external), self.store.path.read_text('utf8'))
        self.assertEqual((await self.call_at(url, 'read_log', scope='logs', path='app.log'))['lines'],
                         ['ERROR in worker'])
        for path in ('../app.log', 'secret.txt', 'private.log', str(external / 'app.log')):
            self.assertIn('error', await self.call_at(url, 'read_log', scope='logs', path=path))
        local = await self.rpc('tools/call', {'name': 'find_files', 'arguments': {'scope': 'logs'}}, local=True)
        self.assertTrue(local['isError'])
        await self.api('detach-logs', nonce=nonce)
        self.assertIn('error', await self.call_at(url, 'read_log', scope='logs', path='app.log'))
        await self.api('attach-logs', nonce=nonce, path=str(external))
        await self.api('workspace-revoke', nonce=nonce)
        _, new, _ = await self.issue(mode='standard', tools=['find_files', 'read_log'])
        self.assertIn('error', await self.call_at(new, 'find_files', scope='logs'))

    async def test_external_log_late_result_is_discarded_when_detached(self):
        external = temporary(self)
        (external / 'app.log').write_bytes(b'SECRET\n')
        issued, url, _ = await self.issue(mode='standard', tools=['read_log'])
        await self.api('attach-logs', nonce=issued['nonce'], path=str(external))
        started, release = threading.Event(), threading.Event()

        def delayed(tree, args):
            started.set()
            release.wait(5)
            return {'lines': ['SECRET']}

        with patch('gateway.workspace.read_log', side_effect=delayed):
            call = asyncio.create_task(self.call_at(url, 'read_log', scope='logs', path='app.log'))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                await self.api('detach-logs', nonce=issued['nonce'])
                await self.api('attach-logs', nonce=issued['nonce'], path=str(external))
            finally:
                release.set()
            data = await call
        self.assertIn('error', data)
        self.assertNotIn('SECRET', str(data))

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_agent_permissions_logs_and_fixed_check(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api('ticket'))['value']
        external = temporary(self)
        (external / 'demo.log').write_bytes(b'live\n')
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 360, 'height': 780})
            page.set_default_timeout(6000)
            errors = []
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            await expect(page.locator('#agent-tools summary')).to_contain_text('0 / 9')
            await page.locator('#agent-tools summary').click()
            await page.locator('#read-tools > summary').click()
            await page.get_by_role('button', name='开启排错组合').click()
            await expect(page.locator('#dialog')).to_contain_text('不会开放命令执行')
            await page.locator('#confirm').click()
            await expect(page.locator('#agent-tools summary')).to_contain_text('3 / 9')
            self.assertNotIn('vision_probe', self.backend.allowed())
            self.assertNotIn('request_tool_check', self.backend.allowed())
            await page.get_by_role('button', name='启用 检查开发工具').click()
            await page.locator('#confirm').click()
            await expect(page.locator('#agent-tools summary')).to_contain_text('4 / 9')
            self.assertNotIn('request_tests', self.backend.allowed())
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            _, url, _ = await self.issue(mode='standard', tools=self.backend.allowed())
            await page.reload()
            await self.expand_workspace(page)
            with patch('gateway.http.pick_directory', return_value=str(external)):
                await page.get_by_role('button', name='添加日志目录').click()
            await expect(page.locator('#dialog')).to_contain_text(str(external))
            await page.locator('#confirm').click()
            detach = page.get_by_role('button', name='撤销日志目录')
            await expect(detach).to_be_visible()
            self.assertEqual((await self.call_at(url, 'find_files', scope='logs'))['items'][0]['path'], 'demo.log')
            await detach.click()
            await expect(page.get_by_role('button', name='添加日志目录')).to_be_visible()
            self.assertIn('error', await self.call_at(url, 'find_files', scope='logs'))
            key = (await self.call_at(url, 'request_tool_check'))['request_id']
            await page.get_by_role('button', name='核对命令').click(timeout=12000)
            await expect(page.locator('#file-diff')).to_contain_text('-NoProfile')
            with patch.dict(os.environ, {'PATH': ''}):
                async with page.expect_response('**/api/approve') as approved:
                    await page.get_by_role('button', name='允许检查一次').click()
                self.assertTrue((await approved.value).ok)
            result = await self.call_at(url, 'request_status', request_id=key)
            self.assertEqual(result['status'], 'completed')
            self.assertFalse(any(result['tools'].values()))
            self.assertFalse(errors)
            await browser.close()

    async def test_image_approval_is_single_use_isolated_and_bounded(self):
        import base64
        from test_workspace_image import make_png, url as png_url

        _, url, _ = await self.issue(mode='hybrid', tools=[
            'read_text', 'write_text', 'edit_text', 'request_image', 'request_tool_check'])
        self.assertIn('error', await self.call_at(url, 'request_image', path='hello.txt'))
        request = await self.call_at(url, 'request_image')
        key = request['request_id']
        self.assertEqual(request['status'], 'pending')
        self.assertIn('error', await self.call_at(url, 'request_image'))
        entry = await self.api('review', request_id=key)
        params = dict(request_id=key, confirm=entry['confirm'])
        await self.api('approve', **params, status=409)
        await self.api('approve-image', **params, image='bad', status=409)
        check = (await self.call_at(url, 'request_tool_check'))['request_id']
        other = await self.api('review', request_id=check)
        raw = make_png(before=[(b'tEXt', b'private' * 11000)])
        await self.api('approve-image', request_id=check, confirm=other['confirm'], image=png_url(raw), status=409)
        for op, size in [('review', 70000), ('approve-image', 3 * 1024 * 1024)]:
            response = await self.client.post(self.panel + '/api/' + op, json={'image': 'A' * size},
                headers={'Authorization': 'Bearer ' + self.hub.admin_token})
            self.assertEqual(response.status_code, 413)
        params['confirm'] = (await self.api('review', request_id=key))['confirm']
        done = await self.api('approve-image', **params, image=png_url(raw))
        self.assertEqual(done, {'status': 'ready'})
        await self.api('approve-image', **params, image=png_url(raw), status=409)
        self.assertNotIn('iVBORw0KGgo', str(await self.api('state')))
        self.assertNotIn('iVBORw0KGgo', self.store.path.read_text('utf8'))
        arguments = {'name': 'request_status', 'arguments': {'request_id': key}}
        self.assertTrue((await self.rpc('tools/call', arguments, local=True))['isError'])
        results = await asyncio.gather(*(self.rpc('tools/call', arguments, url=url) for _ in range(2)))
        self.assertEqual(sorted(len(r['content']) for r in results), [1, 2])
        image = next(r['content'][1] for r in results if len(r['content']) == 2)
        self.assertEqual((image['type'], image['mimeType']), ('image', 'image/png'))
        self.assertEqual(base64.b64decode(image['data']), make_png())
        self.assertEqual((await self.call_at(url, 'request_status', request_id=key))['status'], 'consumed')

    async def test_image_expiry_and_revocation_release_contents(self):
        from test_workspace_image import make_png, url as png_url

        issued, url, _ = await self.issue(mode='standard', tools=['request_image'])
        for expire in (True, False):
            key = (await self.call_at(url, 'request_image'))['request_id']
            confirm = (await self.api('review', request_id=key))['confirm']
            with patch('gateway.workspace.IMAGE_TTL', .05 if expire else 120):
                await self.api('approve-image', request_id=key, confirm=confirm, image=png_url(make_png()))
            if expire:
                await asyncio.sleep(.12)
                self.assertIsNone(self.backend.workspace.shared_image)
                self.assertEqual((await self.call_at(url, 'request_status', request_id=key))['status'], 'expired')
            else:
                await self.api('workspace-revoke', nonce=issued['nonce'])
                self.assertIsNone(self.backend.workspace.shared_image)
                self.assertNotIn(key, self.backend.workspace.results)

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_image_preview_and_stop_background_test(self):
        from playwright.async_api import async_playwright, expect
        from test_workspace_image import make_png

        tests = self.root / 'tests'
        tests.mkdir()
        (tests / 'test_demo.py').write_bytes(b'import time\ntime.sleep(60)\n')
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 360, 'height': 780})
            page.set_default_timeout(12000)
            errors = []
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            await page.locator('#agent-tools summary').click()
            for n, name in enumerate(['启用 运行后台测试', '启用 分享图片'], 1):
                await page.get_by_role('button', name=name).click()
                await page.locator('#confirm').click()
                await expect(page.locator('#agent-tools summary')).to_contain_text(f'{n} / 9')
            _, url, _ = await self.issue(mode='standard', tools=self.backend.allowed())
            key = (await self.call_at(url, 'request_image'))['request_id']
            await page.get_by_role('button', name='选择图片').click()
            send = page.get_by_role('button', name='仅分享这张图')
            await expect(send).to_be_disabled()
            await page.locator('#image-picker').set_input_files({
                'name': 'private-name.png', 'mimeType': 'image/png', 'buffer': make_png(1800, 240)})
            await expect(send).to_be_enabled()
            self.assertEqual(await page.locator('#image-preview').evaluate('e => e.naturalWidth'), 1600)
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            async with page.expect_response('**/api/approve-image') as approved:
                await send.click()
            self.assertTrue((await approved.value).ok)
            result = await self.rpc('tools/call', {'name': 'request_status', 'arguments': {'request_id': key}}, url=url)
            self.assertNotIn('private-name', str(result))
            self.assertEqual(result['content'][1]['type'], 'image')
            key = (await self.call_at(url, 'request_test_job'))['request_id']
            await page.get_by_role('button', name='核对测试').click()
            await expect(page.locator('#dialog')).to_contain_text('120 秒')
            await page.locator('#job-timeout').select_option('1800')
            await page.get_by_role('button', name='信任并运行测试').click()
            await expect(page.locator('#job-status')).to_contain_text('30 分钟')
            await page.get_by_role('button', name='停止后台测试').click()
            self.assertEqual((await self.job_result(url, key))['status'], 'cancelled')
            await expect(page.locator('#job-status')).to_contain_text('已停止')
            self.assertFalse(errors)
            await browser.close()

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_approval_profiles_and_custom(self):
        from playwright.async_api import async_playwright, expect
        from gateway.workspace import READ

        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 360, 'height': 780})
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            profiles = page.locator('#ws-profiles')
            self.assertEqual(await profiles.locator('button').evaluate_all("buttons => buttons.map(b => b.getAttribute('aria-label'))"), ['要求审核', '自动审核', '完整访问'])
            await expect(profiles.get_by_role('button', name='完整访问')).to_be_enabled()
            active = profiles.locator('button[aria-pressed=true]')
            await expect(active).to_have_accessible_name('要求审核')
            await profiles.get_by_role('button', name='自动审核').click()
            await expect(active).to_have_accessible_name('自动审核')
            self.assertEqual(set(self.backend.allowed()), set(READ))
            await profiles.get_by_role('button', name='要求审核').click()
            await expect(active).to_have_accessible_name('要求审核')
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await page.locator('#agent-tools summary').click()
            await page.get_by_role('button', name='启用 运行后台测试').click()
            await page.locator('#confirm').click()
            await expect(page.get_by_role('button', name='停用 运行后台测试')).to_have_attribute('aria-pressed', 'true')
            self.assertIn('request_test_job', self.backend.allowed())
            self.assertNotIn('request_shell', self.backend.allowed())
            await browser.close()

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_hints_follow_the_active_connection_without_private_data(self):
        from playwright.async_api import async_playwright, expect

        issued, url, _ = await self.issue(mode='standard', tools=['find_files', 'read_log', 'task_checkpoint'])
        await self.call_at(url, 'task_checkpoint', note='PRIVATE_TASK_NOTE', expected_revision=0)
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 360, 'height': 780})
            await page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value:{writeText: async text => {window.copied = text;}}})")
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            async def copy(label, marker):
                await page.evaluate('window.copied = null')
                await page.get_by_role('button', name=label).click()
                await page.wait_for_function('window.copied !== null')
                value = await page.evaluate('window.copied')
                self.assertIn(marker, value)
                for secret in [str(self.root), issued['value'], issued['nonce'], 'PRIVATE_TASK_NOTE']:
                    self.assertNotIn(secret, value)
                return value
            data = await copy('复制排错提示词', 'read_log')
            self.assertNotIn('scope="logs"', data)
            resume = await copy('复制续接提示词', 'task_checkpoint')
            self.assertNotIn('draft_status', resume)
            self.assertNotIn('request_status', resume)
            external = temporary(self)
            await self.api('attach-logs', nonce=issued['nonce'], path=str(external))
            await expect(page.get_by_role('button', name='撤销日志目录')).to_be_visible(timeout=12000)
            data = await copy('复制排错提示词', 'scope="logs"')
            self.assertNotIn(str(external), data)
            await self.api('workspace-revoke', nonce=issued['nonce'])
            await expect(page.get_by_role('button', name='复制续接提示词')).to_have_count(0, timeout=12000)
            await browser.close()

    async def test_resume_latest_job_and_local_timeout_control(self):
        (self.root / 'tests').mkdir()
        _, url, _ = await self.issue(mode='standard', tools=['request_test_job', 'task_checkpoint'])
        self.assertIn('error', await self.call_at(url, 'request_test_job', timeout=600))
        key, confirm = await self.job_request(url)
        for timeout in (0, 121, True, '600', 600.0, 1801, None):
            await self.api('approve', request_id=key, confirm=confirm, timeout=timeout, status=409)
        state = await self.call_at(url, 'task_checkpoint')
        self.assertEqual(state['test_job'], {'request_id': key, 'status': 'pending'})
        with patch('gateway.workspace.testjob.run_job', return_value={'status': 'completed', 'exit_code': 5}) as job:
            await self.api('approve', request_id=key, confirm=confirm, timeout=600)
            await self.job_result(url, key)
            self.assertEqual(job.call_args.kwargs, {'timeout': 600})
        await self.client.aclose()
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)
        checkpoint = await self.call_at(url, 'task_checkpoint')
        self.assertEqual(checkpoint['test_job'], {'request_id': key, 'status': 'completed', 'exit_code': 5})
        self.assertEqual(checkpoint['revision'], 0)
        local = await self.rpc('tools/call', {'name': 'task_checkpoint', 'arguments': {}}, local=True)
        self.assertNotIn(key, str(local))
        self.assertNotIn('test_job', json.loads(local['content'][0]['text']))
        second, _ = await self.job_request(url)
        self.assertEqual((await self.call_at(url, 'task_checkpoint'))['test_job']['request_id'], second)
        await self.api('reject', request_id=second)
        self.assertEqual((await self.call_at(url, 'task_checkpoint'))['test_job']['status'], 'rejected')

    async def job_request(self, url):
        data = await self.call_at(url, 'request_test_job')
        self.assertEqual(data.get('status'), 'pending', data)
        key = data['request_id']
        review = await self.api('review', request_id=key)
        self.assertIn('unittest', review['diff'])
        return key, review['confirm']

    async def job_result(self, url, key):
        for _ in range(100):
            outcome = await self.call_at(url, 'request_status', request_id=key)
            if outcome.get('status') != 'running':
                return outcome
            await asyncio.sleep(.05)
        self.fail('background job did not settle')

    async def test_background_job_approved_once_returns_result_without_text(self):
        tests = self.root / 'tests'
        tests.mkdir()
        test = tests / 'test_sample.py'
        code = ('import unittest, pathlib\nclass Demo(unittest.TestCase):\n'
                ' def test_demo(self):\n  pathlib.Path("ran").touch()\n  self.fail("PRIVATE_BODY")\n')
        test.write_text(code, encoding='utf8')
        tools = ['read_text', 'write_text', 'edit_text', 'request_test_job', 'request_tests']
        _, url, _ = await self.issue(mode='hybrid', tools=tools)
        listing = [tool['name'] for tool in await self.list_at(url)]
        self.assertNotIn('request_tests', listing)
        self.assertIn('request_test_job', listing)
        self.assertIn('error', await self.call_at(url, 'request_test_job', command='other'))
        key, confirm = await self.job_request(url)
        self.assertFalse((self.root / 'ran').exists())
        started = await self.api('approve', request_id=key, confirm=confirm)
        self.assertEqual(started['status'], 'running')
        await self.api('approve', request_id=key, confirm=confirm, status=409)
        result = await self.job_result(url, key)
        self.assertEqual(result['status'], 'completed')
        self.assertNotEqual(result['exit_code'], 0)
        self.assertNotIn('PRIVATE_BODY', str(result) + str(await self.api('state')))
        self.assertTrue((self.root / 'ran').exists())
        test.write_text(code.replace('self.fail("PRIVATE_BODY")', 'pass'), encoding='utf8')
        key, confirm = await self.job_request(url)
        await self.api('approve', request_id=key, confirm=confirm)
        self.assertEqual((await self.job_result(url, key))['exit_code'], 0)
        self.assertFalse(self.backend.workspace.journal.entries)

    async def test_background_job_cancel_expire_and_revoke(self):
        (self.root / 'tests').mkdir()
        tools = ['request_test_job', 'read_text', 'write_text', 'edit_text']
        started, exited = threading.Event(), threading.Event()

        def fake(root, cancel, *, timeout=120):
            started.set()
            try:
                return {'status': 'cancelled' if cancel.wait(5) else 'timed_out'}
            finally:
                exited.set()

        with patch('gateway.workspace.testjob.run_job', side_effect=fake):
            for action in ['cancel-test-job', 'workspace-revoke', 'expire', 'tools', 'stop']:
                started.clear()
                exited.clear()
                issued, url, _ = await self.issue(mode='hybrid', tools=tools)
                key, confirm = await self.job_request(url)
                await self.api('approve', request_id=key, confirm=confirm)
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                self.assertEqual((await self.call_at(url, 'request_status', request_id=key))['status'], 'running')
                self.assertIn('error', await self.call_at(url, 'request_test_job'))
                self.assertEqual((await self.call_at(url, 'read_text', path='hello.txt'))['text'], 'hello\r\n')
                if action == 'cancel-test-job':
                    await self.api(action, request_id='stale', status=409)
                    self.assertFalse(exited.is_set())
                    await self.api(action, request_id=key)
                    self.assertEqual((await self.job_result(url, key))['status'], 'cancelled')
                elif action == 'expire':
                    self.backend.grant.workspace_link.expires = 0
                elif action == 'tools':
                    await self.api(action, allowed=['read_text'])
                elif action == 'stop':
                    await self.api(action)
                else:
                    await self.api(action, nonce=issued['nonce'])
                self.assertTrue(await asyncio.to_thread(exited.wait, 2), action)
                await asyncio.sleep(.05)
                self.assertIsNone(self.backend.workspace.info()['test_job'])

    async def switch_client_after_unread_batch(self, url, operations):
        """Send one batch, read only response headers, then replace the whole client."""
        async with self.client.stream(
            "POST",
            url,
            headers={
                "Accept": "application/json, text/event-stream",
                "Host": "gateway.example.ts.net:8443",
            },
            json={
                "jsonrpc": "2.0",
                "id": 77,
                "method": "tools/call",
                "params": {
                    "name": "draft_batch",
                    "arguments": {"expected_revision": 0, "operations": operations},
                },
            },
        ) as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn("application/json", response.headers.get("content-type", ""))
            self.assertFalse(response.is_stream_consumed)
        self.assertTrue(response.is_closed)
        await self.client.aclose()
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)

    async def remaining_chain_operations(self, url, steps, status):
        """Derive work only from current status and actual reads along the chain."""
        status_files = {item["path"]: item["kind"] for item in status["files"]}
        self.assertEqual(len(status_files), status["changed_files"])
        operations = []
        visited = []
        current = "start.txt"
        checksum = None
        for expected in range(1, steps + 1):
            self.assertNotIn(current, visited)
            visited.append(current)
            read = await self.call_at(url, "read_text", path=current)
            self.assertNotIn("error", read, read)
            lines = read["text"].splitlines()
            self.assertEqual(len(lines), 2, read["text"])
            first, second = lines
            if first == f"STEP: {expected}":
                self.assertNotIn(current, status_files)
                operations.append({
                    "op": "edit_text",
                    "path": current,
                    "find": "STEP:",
                    "replacement": "DONE:",
                })
            elif first == f"DONE: {expected}":
                self.assertEqual(status_files.get(current), "modified")
            else:
                self.fail(f"链文件编号或状态异常：{current}")
            if expected < steps:
                self.assertTrue(second.startswith("NEXT: "), read["text"])
                current = second[len("NEXT: "):]
                self.assertTrue(current)
            else:
                self.assertTrue(second.startswith("CHECKSUM: "), read["text"])
                checksum = second[len("CHECKSUM: "):]
                self.assertTrue(checksum)

        if "result.txt" in status_files:
            self.assertEqual(status_files["result.txt"], "created")
            result = await self.call_at(url, "read_text", path="result.txt")
            self.assertNotIn("error", result, result)
            self.assertEqual(result["text"], checksum)
        else:
            self.assertFalse(
                os.path.lexists(self.root / "result.txt"),
                "本机确认失败：result.txt 仍以文件、目录或链接等形式存在",
            )
            operations.append({"op": "write_text", "path": "result.txt", "text": checksum})
        return operations, checksum

    async def check_cross_client_resume(
        self, steps, initial_count, batch_sizes, obstruct_result=False
    ):
        files, checksum = build_sample(steps, draft=True)
        self.assertNotIn("result.txt", files)
        for name, text in files.items():
            (self.root / name).write_bytes(text.encode("utf-8"))

        def disk_bytes():
            return {path.name: path.read_bytes() for path in self.root.iterdir()}

        original = disk_bytes()
        issued, url, _ = await self.issue(advanced=True)
        initial_operations = [
            {"op": "edit_text", "path": path, "find": "STEP:", "replacement": "DONE:"}
            for path in list(files)[:initial_count]
        ]
        replay = {"expected_revision": 0, "operations": initial_operations}
        await self.switch_client_after_unread_batch(url, initial_operations)

        status = await self.call_at(url, "draft_status")
        self.assertEqual(status["revision"], 1)
        self.assertEqual(status["changed_files"], initial_count)
        self.assertEqual(len(status["files"]), initial_count)
        if obstruct_result:
            result_path = self.root / "result.txt"
            result_path.mkdir()
            with self.assertRaisesRegex(AssertionError, "本机确认失败"):
                await self.remaining_chain_operations(url, steps, status)
            self.assertTrue(result_path.is_dir())
            result_path.rmdir()
            self.assertFalse(os.path.lexists(result_path))
            self.assertEqual(await self.call_at(url, "draft_status"), status)
        remaining, actual_checksum = await self.remaining_chain_operations(url, steps, status)
        self.assertEqual(actual_checksum, checksum)
        self.assertEqual(len(remaining), sum(batch_sizes))
        before_replay = await self.api("draft-preview", nonce=issued["nonce"])
        rejected = await self.call_at(url, "draft_batch", **replay)
        self.assertIn("draft_status", rejected["error"])
        self.assertEqual(await self.call_at(url, "draft_status"), status)
        after_replay = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(after_replay["files"], before_replay["files"])
        self.assertEqual(disk_bytes(), original)

        revision = status["revision"]
        changed = status["changed_files"]
        offset = 0
        for size in batch_sizes:
            operations = remaining[offset:offset + size]
            self.assertEqual(len(operations), size)
            submitted = await self.call_at(
                url,
                "draft_batch",
                expected_revision=revision,
                operations=operations,
            )
            expected_revision = revision + 1
            self.assertEqual(submitted["revision"], expected_revision)
            revision = submitted["revision"]
            changed += len(operations)
            self.assertEqual(
                submitted,
                {
                    "status": "drafted",
                    "revision": expected_revision,
                    "changed_files": changed,
                    "operations": size,
                },
            )
            offset += size
        self.assertEqual(offset, len(remaining))

        final_status = await self.call_at(url, "draft_status")
        self.assertEqual(final_status["revision"], revision)
        self.assertEqual(final_status["changed_files"], steps + 1)
        pending, final_checksum = await self.remaining_chain_operations(url, steps, final_status)
        self.assertEqual(pending, [])
        self.assertEqual(final_checksum, checksum)
        self.assertEqual(disk_bytes(), original)

        expected = {
            path: {
                "before": text,
                "after": text.replace("STEP:", "DONE:", 1),
                "kind": "modified",
            }
            for path, text in files.items()
        }
        expected["result.txt"] = {"before": None, "after": checksum, "kind": "created"}
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(preview["count"], steps + 1)
        self.assertEqual(len(preview["files"]), steps + 1)
        actual = {item["path"]: item for item in preview["files"]}
        self.assertEqual(set(actual), set(expected))
        for path, wanted in expected.items():
            for key, value in wanted.items():
                self.assertEqual(actual[path][key], value, f"{path}:{key}")

        applied = await self.api(
            "draft-apply", nonce=issued["nonce"], confirm=preview["confirm"]
        )
        self.assertEqual(applied["count"], steps + 1)
        link = self.backend.grant.workspace_link
        self.assertEqual(link.revision, revision + 1)
        self.assertIsNone(link.draft)
        expected_disk = dict(original)
        for path, text in files.items():
            expected_disk[path] = text.replace("STEP:", "DONE:", 1).encode("utf-8")
        expected_disk["result.txt"] = checksum.encode("utf-8")
        self.assertEqual(disk_bytes(), expected_disk)
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

        await self.api("workspace-revoke", nonce=issued["nonce"])
        history = await self.api("history-preview", request_id=applied["request_id"])
        self.assertEqual(history["op"], "undo_draft")
        self.assertEqual(len(history["files"]), steps + 1)
        undone = await self.api(
            "undo", request_id=applied["request_id"], confirm=history["confirm"]
        )
        self.assertEqual(undone, {})
        self.assertEqual(disk_bytes(), original)
        self.assertEqual(
            [entry["op"] for entry in self.backend.workspace.journal.entries],
            ["undo_draft", "draft"],
        )

    async def test_cross_client_resume_ten_steps_after_unread_response(self):
        await self.check_cross_client_resume(10, 5, (6,), obstruct_result=True)

    async def test_cross_client_resume_thirty_steps_after_unread_response(self):
        await self.check_cross_client_resume(30, 14, (16, 1))

    async def test_temporary_link_diagnostics_methods_status_and_redaction(self):
        issued, url, _ = await self.issue(approve=False)
        headers = {
            "Host": "gateway.example.ts.net:8443",
            "Accept": "application/json, text/event-stream",
            "X-Private": "PRIVATE_HEADER",
        }
        initialize = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "PRIVATE_CLIENT", "version": "1"},
                "capabilities": {},
            },
        }
        self.hub.events.clear()
        self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        self.assertEqual((await self.client.post(url, headers=headers, json=initialize)).status_code, 200)
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertEqual((await self.client.post(url, headers=headers, json=notification)).status_code, 202)
        listed = await self.client.post(
            url, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(
            [tool["name"] for tool in listed.json()["result"]["tools"]],
            ["read_text", "write_text", "edit_text"],
        )
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"):
            self.assertEqual((await self.client.get(self.edge + path, headers=headers)).status_code, 404)
        session_key = "A" * 43
        for discovery in ("oauth-protected-resource", "oauth-authorization-server"):
            path = f"/.well-known/{discovery}/session/{session_key}"
            self.assertEqual((await self.client.get(self.edge + path, headers=headers)).status_code, 404)
        for path in (
            "/.well-known/security.txt",
            "/.well-known/oauth-protected-resource/mcp/no-such-backend",
            "/.well-known/oauth-protected-resource/other",
        ):
            self.assertEqual((await self.client.get(self.edge + path, headers=headers)).status_code, 404)
        logs = str(self.hub.events)
        for label in (
            "临时入口 HEAD 200",
            "临时入口 GET 405",
            "临时入口 POST initialize 200",
            "临时入口 POST notifications/initialized 202",
            "临时入口 POST tools/list 200",
            "临时接入 OAuth 探测 404（根路径）",
            "未匹配授权入口 404（其他路径）",
            "未匹配授权入口 404（资源发现）",
        ):
            self.assertIn(label, logs)
        self.assertEqual(logs.count("临时接入 OAuth 探测 404（前缀路径）"), 2)
        for private in (
            issued["value"],
            issued["nonce"],
            session_key,
            "PRIVATE_HEADER",
            "PRIVATE_CLIENT",
            "security.txt",
            "no-such-backend",
            self.root.name,
        ):
            self.assertNotIn(private, logs)

        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=["read_text", "write_text", "edit_text"],
            mode="draft",
            duration=15,
        )
        self.hub.events.clear()
        result = await self.call_at(url, "read_text", path="hello.txt")
        self.assertEqual(result["text"], "hello\r\n")
        self.assertNotIn("临时入口", str(self.hub.events))
        self.assertNotIn("hello", str(self.hub.events))

    async def test_temporary_link_diagnostics_fragmented_failure_and_silent_invalid(self):
        _, url, _ = await self.issue(approve=False)
        headers = {
            "Host": "gateway.example.ts.net:8443",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self.hub.events.clear()

        async def fragments():
            yield b'{"jsonrpc":"2.0","id":0,"method":"init'
            yield b'ialize","params":{"protocolVersion":"2025-11-25",'
            yield b'"clientInfo":{"name":"PRIVATE_CLIENT","version":"1"},"capabilities":{}}}'

        response = await self.client.post(url, headers=headers, content=fragments())
        self.assertEqual(response.status_code, 200)
        other = await self.client.post(
            url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "PRIVATE_RPC", "params": {"secret": "PRIVATE_BODY"}},
        )
        self.assertEqual(other.status_code, 200)
        refused = await self.client.head(url, headers={**headers, "Authorization": "Bearer PRIVATE_AUTH"})
        self.assertEqual(refused.status_code, 403)
        logs = str(self.hub.events)
        self.assertIn("临时入口 POST initialize 200", logs)
        self.assertIn("临时入口 POST 其他 200", logs)
        self.assertIn("临时入口 HEAD 403", logs)
        for private in ("PRIVATE_RPC", "PRIVATE_BODY", "PRIVATE_CLIENT", "PRIVATE_AUTH"):
            self.assertNotIn(private, logs)

        self.hub.events.clear()
        for invalid in (
            self.edge + "/session/" + "A" * 43,
            self.edge + "/session/not-valid",
            url + "?ticket=PRIVATE_TICKET",
        ):
            self.assertEqual((await self.client.get(invalid, headers=headers)).status_code, 404)
        self.assertNotIn("临时入口", str(self.hub.events))
        self.assertNotIn("PRIVATE_TICKET", str(self.hub.events))

        with patch.object(self.hub, "log", side_effect=RuntimeError("logging unavailable")):
            self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)

    async def test_mode_opt_in_permission_subset_and_stable_descriptions(self):
        global_before = {
            name: tool.description
            for name, tool in self.backend.tools.items()
        }
        for tools in ([], ["read_text"], ["write_text"], ["edit_text"]):
            with self.subTest(tools=tools):
                await self.api("tools", allowed=tools)
                actual = self.backend.workspace_link_tools()
                if self.backend.allowed():
                    await self.api("public", confirm=self.backend.allowed())
                draft_tools = [name for name in actual if name in ("read_text", "write_text", "edit_text")]
                await self.api(
                    "workspace-link", confirm=draft_tools, mode="draft", status=409
                )
                await self.api("private")

        await self.api("tools", allowed=["read_text", "edit_text"])
        await self.api("public", confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools(draft=True)
        for invalid in ("", "DRAFT", "memory", True, 1, [], {}, None):
            await self.api(
                "workspace-link", confirm=tools, mode=invalid, status=409
            )
        await self.api(
            "workspace-link",
            confirm=[*tools, "list_directory"],
            mode="draft",
            status=409,
        )
        self.assertEqual(self.backend.spec.allowed_tools, ["read_text", "request_status", "edit_text"])
        issued = await self.api("workspace-link", confirm=tools, mode="draft")
        link = self.backend.grant.workspace_link
        self.assertEqual(link.mode, "draft")
        self.assertEqual(link.tools, tuple(tools))
        self.assertNotIn("write_text", link.tools)
        self.assertNotIn("request_status", link.tools)
        self.assertEqual(self.backend.info()["workspace_link"]["mode"], "draft")
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        before = await self.list_at(url)
        for tool in before:
            if tool["name"] in ("write_text", "edit_text"):
                self.assertNotIn("request_status", tool["description"])
                self.assertNotIn("仅提交申请，等待用户在本机批准", tool["description"])
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=tools,
            duration=5,
            status=409,
        )
        self.assertFalse(link.active)
        self.assertFalse(self.backend.info()["workspace_link"]["active"])
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=tools,
            mode="standard",
            status=409,
        )
        await self.api(
            "workspace-approve",
            nonce="wrong",
            confirm=tools,
            mode="draft",
            status=409,
        )
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=[*tools, "write_text"],
            mode="draft",
            status=409,
        )
        denied = await self.call_at(url, "edit_text", path="hello.txt", find="hello", replacement="no")
        self.assertIn("草稿", denied["error"])
        await self.api(
            "workspace-approve", nonce=issued["nonce"], confirm=tools, mode="draft"
        )
        after = await self.list_at(url)
        self.assertEqual(before, after)
        note = "修改只存于本次链接的内存草稿，未写回磁盘，成功后可以直接回读并继续编辑。"
        for tool in after:
            self.assertIn(note, tool["description"])
            self.assertIn("UTF-8", tool["description"])
            self.assertIn("256 KiB", tool["description"])
            self.assertEqual(
                tool["inputSchema"],
                self.backend.tools[tool["name"]].inputSchema,
            )
            if tool["name"] in ("write_text", "edit_text"):
                self.assertNotIn("request_status", tool["description"])
                self.assertNotIn("仅提交申请，等待用户在本机批准", tool["description"])
        self.assertNotIn("草稿", global_before["read_text"] or "")
        self.assertIn("仅提交申请，等待用户在本机批准", global_before["write_text"])
        self.assertIn("request_status", global_before["edit_text"])
        self.assertEqual(
            global_before,
            {name: tool.description for name, tool in self.backend.tools.items()},
        )
        await self.api(
            "workspace-approve", nonce=issued["nonce"], confirm=tools, mode="draft", status=409
        )

        await self.api("private")
        await self.api("tools", allowed=["read_text", "write_text", "edit_text"])
        await self.api("public", confirm=self.backend.allowed())
        both_tools = self.backend.workspace_link_tools(draft=True)
        self.assertEqual(both_tools, ["read_text", "write_text", "edit_text"])
        issued_both = await self.api("workspace-link", confirm=both_tools, mode="draft")
        url_both = self.edge + "/session/" + issued_both["value"].rsplit("/", 1)[1]
        before_both = await self.list_at(url_both)
        self.assertEqual(
            {tool["name"] for tool in before_both},
            {"read_text", "write_text", "edit_text"},
        )
        for tool in before_both:
            if tool["name"] in ("write_text", "edit_text"):
                self.assertNotIn("request_status", tool["description"])
                self.assertNotIn("仅提交申请，等待用户在本机批准", tool["description"])
        await self.api(
            "workspace-approve",
            nonce=issued_both["nonce"],
            confirm=both_tools,
            mode="draft",
        )
        self.assertEqual(before_both, await self.list_at(url_both))

    async def test_advanced_status_batch_replay_and_apply_revision(self):
        issued, url, _ = await self.issue(advanced=True)
        link = self.backend.grant.workspace_link
        self.assertTrue(link.advanced)
        self.assertEqual(link.revision, 0)
        self.assertFalse({"draft_status", "draft_batch"}.intersection(self.backend.tools))
        tools = await self.list_at(url)
        self.assertEqual(
            [tool["name"] for tool in tools],
            ["read_text", "write_text", "edit_text", "draft_status", "draft_batch"],
        )
        schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
        for name in ("write_text", "edit_text"):
            self.assertIn("expected_revision", schemas[name]["required"])
            self.assertEqual(schemas[name]["properties"]["expected_revision"]["minimum"], 0)
        self.assertEqual(schemas["draft_status"]["properties"], {})
        self.assertEqual(schemas["draft_batch"]["properties"]["operations"]["maxItems"], 16)
        self.assertEqual(
            await self.call_at(url, "draft_status"),
            {"revision": 0, "changed_files": 0, "files": []},
        )

        first = await self.call_at(
            url,
            "edit_text",
            path="hello.txt",
            find="hello",
            replacement="a",
            expected_revision=0,
        )
        self.assertEqual(first["status"], "drafted")
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["changed_files"], 1)
        stale_preview = await self.api("draft-preview", nonce=issued["nonce"])
        batch = {
            "expected_revision": 1,
            "operations": [
                {"op": "edit_text", "path": "hello.txt", "find": "a", "replacement": "aa"},
                {"op": "write_text", "path": "new.txt", "text": "new\r\n"},
            ],
        }
        second = await self.call_at(url, "draft_batch", **batch)
        self.assertEqual(
            second,
            {"status": "drafted", "revision": 2, "changed_files": 2, "operations": 2},
        )
        await self.api(
            "draft-apply",
            nonce=issued["nonce"],
            confirm=stale_preview["confirm"],
            status=409,
        )
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        replay = await self.call_at(url, "draft_batch", **batch)
        self.assertIn("draft_status", replay["error"])
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "aa\r\n")
        status = await self.call_at(url, "draft_status")
        self.assertEqual(
            status,
            {
                "revision": 2,
                "changed_files": 2,
                "files": [
                    {"path": "hello.txt", "kind": "modified"},
                    {"path": "new.txt", "kind": "created"},
                ],
            },
        )
        for private in ("aa\r\n", "new\r\n", str(self.root), issued["value"], issued["nonce"]):
            self.assertNotIn(private, str(status))
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "new.txt").exists())

        preview = await self.api("draft-preview", nonce=issued["nonce"])
        failed = await self.call_at(
            url,
            "draft_batch",
            expected_revision=2,
            operations=[
                {"op": "write_text", "path": "partial.txt", "text": "PRIVATE_PARTIAL"},
                {"op": "edit_text", "path": "hello.txt", "find": "missing", "replacement": "x"},
            ],
        )
        self.assertIn("匹配", failed["error"])
        self.assertEqual(await self.call_at(url, "draft_status"), status)
        self.assertNotIn("PRIVATE_PARTIAL", str(self.hub.events))
        self.assertNotIn("PRIVATE_PARTIAL", str(preview))
        applied = await self.api(
            "draft-apply", nonce=issued["nonce"], confirm=preview["confirm"]
        )
        self.assertEqual(applied["count"], 2)
        self.assertEqual((self.root / "hello.txt").read_bytes(), b"aa\r\n")
        self.assertEqual((self.root / "new.txt").read_bytes(), b"new\r\n")
        self.assertFalse((self.root / "partial.txt").exists())
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)
        self.assertEqual(
            await self.call_at(url, "draft_status"),
            {"revision": 3, "changed_files": 0, "files": []},
        )
        stale = await self.call_at(url, "draft_batch", **{**batch, "expected_revision": 2})
        self.assertIn("draft_status", stale["error"])
        self.assertEqual((self.root / "hello.txt").read_bytes(), b"aa\r\n")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

    async def test_advanced_issue_strict_validation_and_non_advanced_isolation(self):
        base = ["read_text", "write_text", "edit_text"]
        advanced_tools = [*base, "draft_status", "draft_batch"]
        await self.api("tools", allowed=base)
        await self.api("public", confirm=self.backend.allowed())
        for invalid in (None, 0, 1, "true", [], {}):
            await self.api(
                "workspace-link",
                confirm=advanced_tools,
                mode="draft",
                advanced=invalid,
                status=409,
            )
        await self.api(
            "workspace-link", confirm=advanced_tools, mode="standard", advanced=True, status=409
        )
        await self.api(
            "workspace-link", confirm=[*base, "draft_batch", "draft_status"], mode="draft", advanced=True, status=409
        )
        for missing in base:
            await self.api("tools", allowed=[name for name in base if name != missing])
            await self.api("public", confirm=self.backend.allowed())
            self.assertEqual(self.backend.workspace_link_tools(draft=True, advanced=True), [])
            await self.api(
                "workspace-link",
                confirm=advanced_tools,
                mode="draft",
                advanced=True,
                status=409,
            )
        await self.api("tools", allowed=base)
        await self.api("public", confirm=self.backend.allowed())
        issued = await self.api(
            "workspace-link", confirm=advanced_tools, mode="draft", advanced=True
        )
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        self.assertEqual([tool["name"] for tool in await self.list_at(url)], advanced_tools)
        self.assertIn("尚未批准", (await self.call_at(url, "draft_status"))["error"])
        for advanced in (False, 0, 1, "true", None):
            await self.api(
                "workspace-approve",
                nonce=issued["nonce"],
                confirm=advanced_tools,
                mode="draft",
                advanced=advanced,
                status=409,
            )
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=advanced_tools,
            mode="draft",
            status=409,
        )
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=advanced_tools,
            mode="draft",
            advanced=True,
        )
        for revision in (None, True, False, -1, 0.0, "0"):
            arguments = {"path": "hello.txt", "text": "invalid"}
            if revision is not None:
                arguments["expected_revision"] = revision
            self.assertIn("error", await self.call_at(url, "write_text", **arguments))
        invalid_batches = [
            {"expected_revision": 0, "operations": []},
            {
                "expected_revision": 0,
                "operations": [
                    {"op": "write_text", "path": "hello.txt", "text": "x"}
                ] * 17,
            },
            {"expected_revision": 0, "operations": [{"op": "read_text", "path": "hello.txt"}]},
            {
                "expected_revision": 0,
                "operations": [{"op": "write_text", "path": "hello.txt", "text": "x", "find": "x"}],
            },
            {
                "expected_revision": 0,
                "operations": [{"op": "edit_text", "path": "hello.txt", "find": "", "replacement": "x"}],
            },
            {"expected_revision": True, "operations": [{"op": "write_text", "path": "hello.txt", "text": "x"}]},
            {"operations": [{"op": "write_text", "path": "hello.txt", "text": "x"}]},
        ]
        for arguments in invalid_batches:
            self.assertIn("error", await self.call_at(url, "draft_batch", **arguments))
        self.assertEqual(
            await self.call_at(url, "draft_status"),
            {"revision": 0, "changed_files": 0, "files": []},
        )
        self.assertIn("error", await self.call_at(url, "draft_status", extra=True))
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        await self.api("workspace-revoke", nonce=issued["nonce"])

        _, ordinary_draft, _ = await self.issue()
        self.assertEqual(
            [tool["name"] for tool in await self.list_at(ordinary_draft)], base
        )
        self.assertIn("error", await self.call_at(ordinary_draft, "draft_status"))
        self.assertIn(
            "error",
            await self.call_at(
                ordinary_draft,
                "draft_batch",
                expected_revision=0,
                operations=[{"op": "write_text", "path": "hello.txt", "text": "x"}],
            ),
        )
        normal = await self.call_at(ordinary_draft, "write_text", path="hello.txt", text="normal")
        self.assertEqual(normal["status"], "drafted")
        self.assertNotIn("revision", normal)
        self.assertIn(
            "error",
            await self.call_at(
                ordinary_draft, "write_text", path="hello.txt", text="again", expected_revision=1
            ),
        )
        await self.api("private")
        _, standard, _ = await self.issue(mode=None)
        self.assertNotIn("draft_status", [tool["name"] for tool in await self.list_at(standard)])
        self.assertIn("error", await self.call_at(standard, "draft_status"))
        self.assertFalse({"draft_status", "draft_batch"}.intersection(self.backend.spec.allowed_tools))

    async def test_advanced_concurrency_cancellation_revocation_and_conflict(self):
        _, url, _ = await self.issue(advanced=True)
        first = await self.call_at(
            url, "write_text", path="hello.txt", text="a", expected_revision=0
        )
        self.assertEqual(first["revision"], 1)
        single = {
            "path": "hello.txt",
            "find": "a",
            "replacement": "b",
            "expected_revision": 1,
        }
        batch = {
            "expected_revision": 1,
            "operations": [{"op": "write_text", "path": "second.txt", "text": "second"}],
        }
        outcomes = await asyncio.gather(
            self.call_at(url, "edit_text", **single),
            self.call_at(url, "draft_batch", **batch),
        )
        self.assertEqual(sum("error" not in item for item in outcomes), 1)
        self.assertEqual(sum("error" in item for item in outcomes), 1)
        status = await self.call_at(url, "draft_status")
        self.assertEqual(status["revision"], 2)
        retries = await asyncio.gather(
            self.call_at(url, "edit_text", **single),
            self.call_at(url, "draft_batch", **batch),
        )
        for item in retries:
            self.assertIn("draft_status", item["error"])
        self.assertEqual((await self.call_at(url, "draft_status"))["revision"], 2)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "second.txt").exists())

        (self.root / "hello.txt").write_bytes(b"outside")
        conflict = await self.call_at(url, "draft_status")
        self.assertIn("冲突", conflict["error"])
        conflict_batch = await self.call_at(
            url,
            "draft_batch",
            expected_revision=2,
            operations=[{"op": "write_text", "path": "conflict.txt", "text": "PRIVATE_CONFLICT"}],
        )
        self.assertIn("冲突", conflict_batch["error"])
        self.assertNotIn("PRIVATE_CONFLICT", str(self.hub.events))
        self.assertEqual(self.backend.grant.workspace_link.revision, 2)
        self.assertFalse((self.root / "conflict.txt").exists())
        (self.root / "hello.txt").write_bytes(self.original)
        before = await self.call_at(url, "draft_status")
        self.assertEqual(before["revision"], 2)

        original_write = Draft.write_text

        def external_change_during_second(draft, path, text):
            original_write(draft, path, text)
            if path == "later.txt":
                (self.root / "hello.txt").write_bytes(b"outside during batch")

        with patch.object(Draft, "write_text", external_change_during_second):
            during_batch = await self.call_at(
                url,
                "draft_batch",
                expected_revision=2,
                operations=[
                    {"op": "write_text", "path": "hello.txt", "text": "PRIVATE_MID_BATCH"},
                    {"op": "write_text", "path": "later.txt", "text": "later"},
                ],
            )
        self.assertIn("冲突", during_batch["error"])
        self.assertEqual(self.backend.grant.workspace_link.revision, 2)
        self.assertEqual((self.root / "hello.txt").read_bytes(), b"outside during batch")
        self.assertFalse((self.root / "later.txt").exists())
        self.assertNotIn("PRIVATE_MID_BATCH", str(self.hub.events))
        (self.root / "hello.txt").write_bytes(self.original)
        self.assertEqual(await self.call_at(url, "draft_status"), before)

        started = threading.Event()
        release = threading.Event()
        original_batch = Draft.apply_batch

        def blocked_batch(draft, operations):
            started.set()
            release.wait(3)
            return original_batch(draft, operations)

        link = self.backend.grant.workspace_link
        guard = caller.set((True, link))
        try:
            with patch.object(Draft, "apply_batch", blocked_batch):
                task = asyncio.create_task(
                    self.backend.call(
                        "draft_batch",
                        {
                            "expected_revision": 2,
                            "operations": [
                                {"op": "write_text", "path": "cancel.txt", "text": "PRIVATE_CANCEL"}
                            ],
                        },
                    )
                )
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(task.done())
                self.assertTrue(self.backend.serial.locked())
                release.set()
                cancelled = await asyncio.gather(task, return_exceptions=True)
                self.assertIsInstance(cancelled[0], asyncio.CancelledError)
        finally:
            release.set()
            caller.reset(guard)
        self.assertEqual(await self.call_at(url, "draft_status"), before)
        self.assertNotIn("PRIVATE_CANCEL", str(self.hub.events))
        self.assertFalse((self.root / "cancel.txt").exists())

        started.clear()
        release.clear()
        link = self.backend.grant.workspace_link
        guard = caller.set((True, link))
        try:
            with patch.object(Draft, "apply_batch", blocked_batch):
                task = asyncio.create_task(
                    self.backend.call(
                        "draft_batch",
                        {
                            "expected_revision": 2,
                            "operations": [
                                {"op": "write_text", "path": "revoked.txt", "text": "PRIVATE_REVOKE"}
                            ],
                        },
                    )
                )
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.backend.grant.workspace_link = None
                link.discard_draft()
                release.set()
                refused = await task
                self.assertTrue(refused.isError)
        finally:
            release.set()
            caller.reset(guard)
        self.assertNotIn("PRIVATE_REVOKE", str(self.hub.events))
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "revoked.txt").exists())
        await self.rpc("tools/list", url=url, status=404)

    async def test_continuous_mcp_edit_create_conflict_and_legacy_flow(self):
        issued, url, tools = await self.issue()
        self.assertEqual(
            (await self.call_at(url, "read_text", path="hello.txt"))["text"],
            "hello\r\n",
        )
        first = await self.call_at(
            url, "edit_text", path="hello.txt", find="hello", replacement="phase1"
        )
        self.assertEqual(first["status"], "drafted")
        self.assertIn("未写回", first["message"])
        self.assertEqual(
            (await self.call_at(url, "read_text", path="hello.txt"))["text"],
            "phase1\r\n",
        )
        second = await self.call_at(
            url, "edit_text", path="hello.txt", find="phase1", replacement="phase2"
        )
        self.assertEqual(second["status"], "drafted")
        self.assertEqual(
            (await self.call_at(url, "read_text", path="hello.txt"))["text"],
            "phase2\r\n",
        )
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual(
            (await self.call_at(url, "write_text", path="new.txt", text="first\r\n"))["status"],
            "drafted",
        )
        self.assertEqual(
            (await self.call_at(url, "read_text", path="new.txt"))["text"],
            "first\r\n",
        )
        await self.call_at(url, "edit_text", path="new.txt", find="first", replacement="second")
        self.assertEqual(
            (await self.call_at(url, "read_text", path="new.txt"))["text"],
            "second\r\n",
        )
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual(self.backend.workspace.pending, {})
        self.assertEqual(self.backend.workspace.journal.entries, [])
        state = await self.api("state")
        self.assertNotIn("phase1", str(state))
        self.assertNotIn("phase2", str(state))
        self.assertNotIn(issued["value"], str(state) + self.store.path.read_text("utf-8"))

        local = await self.rpc(
            "tools/call",
            {"name": "write_text", "arguments": {"path": "hello.txt", "text": "local"}},
            local=True,
        )
        self.assertEqual(json.loads(local["content"][0]["text"])["status"], "pending")
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.backend.workspace.pending.clear()

        (self.root / "hello.txt").write_text("outside", "utf-8")
        conflict = await self.call_at(url, "read_text", path="hello.txt")
        self.assertIn("冲突", conflict["error"])
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "outside")
        await self.api("workspace-revoke", nonce=issued["nonce"])
        await self.rpc("tools/list", url=url, status=404)
        (self.root / "hello.txt").write_bytes(self.original)
        _, ordinary, _ = await self.issue(mode=None)
        ordinary_tools = await self.list_at(ordinary)
        self.assertIn("request_status", [tool["name"] for tool in ordinary_tools])
        for tool in ordinary_tools:
            if tool["name"] in ("write_text", "edit_text"):
                self.assertIn("仅提交申请，等待用户在本机批准", tool["description"])
                self.assertIn("request_status", tool["description"])
        self.assertEqual(
            (await self.call_at(ordinary, "read_text", path="hello.txt"))["text"],
            "hello\r\n",
        )
        pending = await self.call_at(
            ordinary, "edit_text", path="hello.txt", find="hello", replacement="ordinary"
        )
        self.assertEqual(pending["status"], "pending")
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

    async def test_each_lifecycle_invalidates_draft_and_new_link_starts_on_disk(self):
        endings = ("workspace-revoke", "replace", "tools", "stop", "restart", "private", "timeout", "until_stop")
        for ending in endings:
            with self.subTest(ending=ending):
                duration = "until_stop" if ending == "until_stop" else 15
                issued, url, tools = await self.issue(duration=duration)
                await self.call_at(url, "write_text", path="hello.txt", text="draft")
                self.assertEqual(
                    (await self.call_at(url, "read_text", path="hello.txt"))["text"],
                    "draft",
                )
                old_link = self.backend.grant.workspace_link
                self.assertEqual(old_link.mode, "draft")
                if ending == "timeout":
                    end = self.backend.info()["workspace_link"]["expires"]
                    with patch("gateway.course_link.time", return_value=end):
                        self.assertIsNone(self.backend.info()["workspace_link"])
                if ending == "replace":
                    await self.api("private")
                    await self.api("public", confirm=self.backend.allowed())
                elif ending == "tools":
                    await self.api("tools", allowed=["read_text", "write_text", "edit_text"])
                elif ending in ("stop", "restart", "private"):
                    await self.api(ending)
                elif ending == "workspace-revoke":
                    await self.api(ending, nonce=issued["nonce"])
                else:
                    await self.api("private")
                if ending in ("tools", "restart", "private", "replace", "until_stop"):
                    await self.api("private")
                await self.rpc("tools/list", url=url, status=404)
                self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
                if ending == "stop":
                    await self.api("start")
                _, fresh, _ = await self.issue()
                self.assertEqual(
                    (await self.call_at(fresh, "read_text", path="hello.txt"))["text"],
                    "hello\r\n",
                )
                self.assertEqual(old_link.mode, "draft")
                await self.api("private")

    async def test_operation_finishing_after_revocation_cannot_restore_draft(self):
        issued, url, _ = await self.issue()
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "hello\r\n")
        started = asyncio.Event()
        original_read = self.backend.grant.workspace_link.draft.read_text

        def revoked_read(path):
            started.set()
            link = self.backend.grant.workspace_link
            self.backend.grant.workspace_link = None
            link.discard_draft()
            return original_read(path)

        with patch.object(self.backend.grant.workspace_link.draft, "read_text", side_effect=revoked_read):
            result = await self.call_at(url, "read_text", path="hello.txt")
        self.assertTrue(started.is_set())
        self.assertIn("草稿", result["error"])
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        _, fresh, _ = await self.issue()
        self.assertEqual(
            (await self.call_at(fresh, "read_text", path="hello.txt"))["text"],
            "hello\r\n",
        )


    async def test_hybrid_reads_batch_draft_pending_request_preview_and_revoke(self):
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "match.txt").write_bytes(b"hello from search\r\n")
        allowed = [
            "list_directory", "read_text", "search_text", "stat_path",
            "request_status", "write_text", "edit_text", "make_directory",
            "copy_file", "move_file", "trash_file", "request_tests",
        ]
        issued, url, _ = await self.issue(mode="hybrid", tools=allowed)
        expected = [
            "list_directory", "read_text", "search_text", "stat_path",
            "write_text", "edit_text", "draft_status", "draft_batch",
            "make_directory", "copy_file", "move_file", "trash_file", "request_status",
        ]
        link = self.backend.grant.workspace_link
        self.assertEqual(link.mode, "hybrid")
        self.assertFalse(link.advanced)
        self.assertEqual(list(link.tools), expected)
        self.assertNotIn("request_tests", link.tools)
        self.assertEqual(self.backend.info()["workspace_link"]["changed_files"], 0)
        tools = await self.list_at(url)
        self.assertEqual([tool["name"] for tool in tools], expected)
        schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
        for name in ("write_text", "edit_text", "draft_batch"):
            self.assertIn("expected_revision", schemas[name]["required"])
        self.assertIn("内存草稿", next(t for t in tools if t["name"] == "write_text")["description"])
        self.assertIn("等待用户在本机批准", next(t for t in tools if t["name"] == "make_directory")["description"])

        self.assertIn("hello.txt", str(await self.call_at(url, "list_directory", path=".")))
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "hello\r\n")
        found = await self.call_at(url, "search_text", path=".", query="from search")
        self.assertEqual(found["items"][0]["path"], "nested/match.txt")
        self.assertEqual((await self.call_at(url, "stat_path", path="hello.txt"))["bytes"], 7)
        self.assertEqual(
            await self.call_at(url, "draft_status"),
            {"revision": 0, "changed_files": 0, "files": []},
        )
        drafted = await self.call_at(
            url,
            "draft_batch",
            expected_revision=0,
            operations=[
                {"op": "edit_text", "path": "hello.txt", "find": "hello", "replacement": "hybrid"},
                {"op": "write_text", "path": "drafted.txt", "text": "memory only\r\n"},
            ],
        )
        self.assertEqual(
            drafted,
            {"status": "drafted", "revision": 1, "changed_files": 2, "operations": 2},
        )
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "hybrid\r\n")
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "drafted.txt").exists())
        self.assertEqual(self.backend.workspace.journal.entries, [])

        pending = await self.call_at(url, "make_directory", path="approved-later")
        self.assertEqual(pending["status"], "pending")
        self.assertFalse((self.root / "approved-later").exists())
        self.assertEqual(
            (await self.call_at(url, "request_status", request_id=pending["request_id"]))["status"],
            "pending",
        )
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(preview["count"], 2)
        self.assertEqual({item["path"] for item in preview["files"]}, {"hello.txt", "drafted.txt"})
        self.assertIn("hybrid", preview["files"][0]["after"] + preview["files"][1]["after"])
        await self.api("workspace-revoke", nonce=issued["nonce"])
        await self.api("review", request_id=pending["request_id"], status=409)
        await self.api("draft-preview", nonce=issued["nonce"], status=409)
        await self.rpc("tools/list", url=url, status=404)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "drafted.txt").exists())
        self.assertFalse((self.root / "approved-later").exists())

    async def test_hybrid_whole_draft_apply_uses_versioned_lifecycle(self):
        allowed = [
            "list_directory", "read_text", "search_text", "stat_path",
            "write_text", "edit_text", "make_directory", "copy_file", "move_file", "trash_file",
        ]
        issued, url, _ = await self.issue(mode="hybrid", tools=allowed)
        pending = await self.call_at(url, "make_directory", path="approved-directory")
        review = await self.api("review", request_id=pending["request_id"])
        await self.api("approve", request_id=pending["request_id"], confirm=review["confirm"])
        self.assertTrue((self.root / "approved-directory").is_dir())
        self.assertEqual(
            (await self.call_at(url, "request_status", request_id=pending["request_id"]))["status"],
            "completed",
        )
        drafted = await self.call_at(
            url, "write_text", path="hello.txt", text="applied by hybrid", expected_revision=0
        )
        self.assertEqual(drafted["revision"], 1)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        applied = await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"])
        self.assertEqual(applied["count"], 1)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "applied by hybrid")
        self.assertEqual(
            await self.call_at(url, "draft_status"),
            {"revision": 2, "changed_files": 0, "files": []},
        )
        self.assertEqual(len(self.backend.workspace.journal.entries), 2)
        await self.api("workspace-revoke", nonce=issued["nonce"])


if __name__ == "__main__":
    unittest.main()
