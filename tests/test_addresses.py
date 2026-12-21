"""Named address behaviour through the admin and public listeners on loopback only."""
import asyncio
import json
import os
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from gateway.config import ROOT, Store
from gateway.runtime import Hub
from gateway.server import bind, serve
from gateway.tunnel import Tunnel

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
else:
    from test_workspace_draft_mcp import WorkspaceRpc, temporary


@unittest.skipUnless(os.name == 'nt', 'Windows workspaces + DPAPI')
class Addresses(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def snapshot(self):
        return (await self.api('state'))['addresses']

    async def change(self, action, id=None, status=200, **data):
        revision = (await self.snapshot())['revision']
        return await self.api('address', action=action, id=id, revision=revision, status=status, **data)

    async def commit(self, action, id=None, **data):
        review = await self.change(action, id, **data)
        return await self.change('confirm', ticket=review['ticket'], acknowledge=True)

    def fields(self, slug, **updates):
        return dict(dict(name='开发助手', slug=slug, workspaces=[self.sid], services=[], skills=[],
                         mode='ask', remember=False, policy='manual'), **updates)

    async def create(self, slug, **data):
        item = await self.commit('create', **self.fields(slug, **data))
        path = urlsplit((await self.change('copy', item['id']))['value']).path
        self.assertRegex(path, '^/' + slug + '/[A-Za-z0-9_-]{43}$')
        return item['id'], self.edge + path

    async def test_primary_is_per_address_and_no_implicit_cross_workspace(self):
        root = temporary(self)
        (root / 'hello.txt').write_bytes(b'second')
        other = (await self.api('add-folder', path=str(root)))['id']
        await self.api('tools', sid=other, allowed=['read_text', 'search_text'])
        await self.api('tools', allowed=['read_text'])
        first, a = await self.create('dev', workspaces=[self.sid, other])
        _, b = await self.create('other', workspaces=[other])
        tools = {tool['name']: tool for tool in await self.list_at(a)}
        self.assertEqual(set(tools), {'list_workspaces', 'read_text', 'search_text'})
        self.assertEqual(tools['read_text']['inputSchema']['properties']['workspace']['enum'], [self.sid, other])
        self.assertEqual((await self.call_at(a, 'list_workspaces'))['primary'], self.sid)
        self.assertIn('error', await self.call_at(b, 'read_text', path='hello.txt', workspace=self.sid))
        self.assertIn('error', await self.call_at(a, 'search_text', query='hello'))
        async def read(url, **kw):
            return (await self.call_at(url, 'read_text', path='hello.txt', **kw))['text']
        self.assertEqual(await asyncio.gather(read(a), read(b), read(a, workspace=other), read(a)),
                         ['hello\r\n', 'second', 'second', 'hello\r\n'])
        await self.commit('edit', first, **self.fields('dev', workspaces=[other, self.sid]))
        self.assertEqual(await read(a), 'second')
        await self.change('pause', first)
        await self.rpc('tools/list', url=a, status=404)
        self.assertEqual(await read(b), 'second')
        await self.commit('resume', first)
        self.assertEqual(await read(a), 'second')
        await self.change('reset', first)
        await self.rpc('tools/list', url=a, status=404)
        self.assertNotEqual(a, self.edge + urlsplit((await self.change('copy', first))['value']).path)
        await self.change('delete', first)
        self.assertEqual(len((await self.snapshot())['items']), 1)

    async def test_private_secret_stale_ticket_and_revocation(self):
        secret = secrets.token_urlsafe(32)
        fields = self.fields('custom', key=secret)
        review = await self.change('create', **fields)
        self.assertNotIn(secret, str(review))
        await self.api('tools', allowed=['read_text'])
        await self.change('confirm', ticket=review['ticket'], acknowledge=True, status=409)
        item, a = await self.create('custom', key=secret)
        self.assertTrue(a.endswith('/' + secret))
        await self.change('create', **self.fields('custom'), status=409)
        await self.change('create', **self.fields('abc', key=secret), status=409)
        await self.rpc('tools/list', url=a + '?unused=1', status=404)
        await self.rpc('tools/list', url=a.replace('/custom/', '/other/'), status=404)
        self.assertNotIn(secret, json.dumps(await self.api('state')) + self.store.path.read_text('utf8'))
        self.assertEqual((await self.snapshot())['items'][0]['tail'], secret[-4:])
        await self.api('tools', allowed=['read_text', 'search_text'])
        await self.rpc('tools/list', url=a, status=404)
        self.assertEqual((await self.snapshot())['items'][0]['phase'], 'changed')
        await self.commit('resume', item)
        self.assertIn('search_text', [t['name'] for t in await self.list_at(a)])

    async def test_stdio_engine_restart_preserves_approved_manifest(self):
        # In the Go suite this also covers Python -> Go -> Python, with the
        # exact same approved address and no automatic re-approval.
        backend = self.hub.backends['demo']
        spec = backend.spec
        spec.command, spec.cwd, spec.adapter = '{python}', str(self.root), 'standard'
        spec.args = ['-I', '-B', str(ROOT / 'tests/fixtures/stdio_probe.py')]
        spec.env, spec.allowed_tools = {'MODE': 'annotated'}, ['echo']
        with patch.dict(os.environ, DESKPIER_MCP_ENGINE='python'):
            await self.api('start', sid='demo')
        _, url = await self.create('compatible', workspaces=[], services=['demo'], policy='auto')
        approved = await self.list_at(url)
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0]['x-extension'], 'v1')
        for engine in (os.getenv('DESKPIER_MCP_ENGINE', 'python'), 'python'):
            with patch.dict(os.environ, DESKPIER_MCP_ENGINE=engine):
                await self.api('restart', sid='demo')
            self.assertEqual(backend.info()['mcp_engine'], engine)
            self.assertEqual(await self.list_at(url), approved)
            result = await self.rpc('tools/call', {'name': approved[0]['name'], 'arguments': {}}, url=url)
            self.assertEqual(result['content'][0]['text'], '答复')

    async def test_only_selected_mcp_and_skills(self):
        await self.api('start', sid='demo')
        for name in ('first', 'private'):
            await self.hub.library.update(dict(revision=self.hub.library.revision, action='import',
                                               text=f'---\nname: {name}\ndescription: Test\n---\nBody {name}'))
        _, a = await self.create('leaf', workspaces=[], services=['demo'], skills=['first'])
        _, b = await self.create('docs', workspaces=[], skills=['private'])
        names = [t['name'] for t in await self.list_at(a)]
        self.assertNotIn('read_text', names)
        self.assertEqual(set(t['name'] for t in await self.list_at(b)), {'list_skills', 'read_skill'})
        self.assertEqual((await self.call_at(a, 'list_skills'))['skills'][0]['name'], 'first')
        self.assertNotIn('private', str(await self.rpc('tools/call', {'name': 'read_skill', 'arguments': {'name': 'private'}}, url=a)))
        courses = next(n for n in names if 'get_courses' in n)
        self.assertNotIn('error', await self.call_at(a, courses))
        self.assertEqual(self.hub.backends['demo'].calls.snapshot()['rows'][0]['source'], 'address')
        self.assertIn('error', await self.call_at(b, courses))
        await self.api('tools', sid='demo', allowed=[])
        await self.rpc('tools/list', url=a, status=404)
        self.assertEqual(len(await self.list_at(b)), 2)
        await self.hub.library.update(dict(revision=self.hub.library.revision, action='remove', key='skill:private'))
        await self.rpc('tools/list', url=b, status=404)

    async def test_access_and_task_state_are_per_address(self):
        await self.api('tools', allowed=['read_text', 'write_text', 'request_shell', 'task_checkpoint'])
        first, a = await self.create('main', mode='full', remember=True, policy='auto')
        second, b = await self.create('review')
        for url, note in ((a, 'one'), (b, 'two')):
            await self.call_at(url, 'task_checkpoint', expected_revision=0, note=note)
        self.assertEqual((await self.call_at(a, 'task_checkpoint'))['note'], 'one')
        result = await self.call_at(a, 'request_shell', command="Write-Output 'address-ok'")
        self.assertEqual(result['status'], 'completed', result)
        self.assertIn('address-ok', str(result))
        result = await self.call_at(a, 'write_text', path='new.txt', text='one')
        self.assertEqual(result['status'], 'completed', result)
        request = asyncio.create_task(self.call_at(b, 'write_text', path='new.txt', text='two'))
        for _ in range(60):
            if self.backend.workspace.pending or request.done():
                break
            await asyncio.sleep(.04)
        self.assertTrue(self.backend.workspace.pending)
        await self.change('pause', second)
        self.assertIn('error', await asyncio.wait_for(request, 3))
        self.assertEqual((self.root / 'new.txt').read_bytes(), b'one')
        await self.api('restart')
        entry = next(s for s in (await self.snapshot())['items'] if s['id'] == first)
        self.assertEqual((entry['phase'], entry['full'], entry['mode']), ('active', False, 'full'))
        self.assertEqual((await self.call_at(a, 'task_checkpoint'))['revision'], 0)
        await self.commit('full', first)
        self.assertTrue((await self.snapshot())['items'][0]['full'])
        await self.api('emergency-stop')
        await self.rpc('tools/list', url=a, status=404)

    async def test_tunnel_reuse_and_cold_resume(self):
        self.hub.tunnel = Tunnel(self.hub)
        with patch('gateway.tunnel.inspect_route', return_value=True):
            first, _ = await self.create('always', policy='auto')
            _, b = await self.create('manual')
            await self.change('pause', first)
            self.assertEqual(self.hub.tunnel.mode, 'external')
            self.assertTrue(await self.list_at(b))
            await self.commit('resume', first)
            cold = Hub(Store(self.store.path), self.hub.base)
            try:
                await cold.backends[self.sid].start()
                await cold.addresses.restore()
                self.assertEqual([s['phase'] for s in cold.addresses.snapshot()['items']], ['active', 'offline'])
            finally:
                await cold.close()
            with patch.object(self.store, 'save', side_effect=OSError()):
                self.assertIn('warning', await self.api('emergency-stop'))
            cold = Hub(Store(self.store.path), self.hub.base)
            try:
                await cold.backends[self.sid].start()
                await cold.addresses.restore()
                self.assertFalse(cold.addresses.active)
            finally:
                await cold.close()

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_add_and_select_primary(self):
        from playwright.async_api import async_playwright, expect
        await self.api('tools', allowed=['read_text', 'request_shell'])
        ticket = (await self.api('ticket'))['value']
        root = temporary(self)
        (root / 'hello.txt').write_bytes(b'new-primary')
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 320, 'height': 740})
            page.set_default_timeout(6000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            await page.add_init_script("Object.defineProperty(navigator,'clipboard',{value:{writeText:async v=>{window.copied=v}}})")
            await page.goto(self.panel + '/#' + ticket)
            button = lambda text: page.get_by_role('button', name=text, exact=True)
            await button('固定地址').click()
            await button('添加固定地址').first.click()
            await page.get_by_placeholder('例如：日常研发工作区').fill('常用项目')
            await page.get_by_placeholder('留空自动生成，如 dev-main').fill('work')
            await page.locator('.dp-addr-pick-chip').first.click()
            with patch('gateway.http.pick_directory', return_value=str(root)):
                await button('添加新工作区').click()
                await button('设为主要').click()
            await page.locator('input[value=full]').check()
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await button('创建固定地址').click()
            await expect(page.locator('#dialog')).to_contain_text('PowerShell')
            await page.keyboard.press('Escape')
            await expect(page.get_by_placeholder('例如：日常研发工作区')).to_have_value('常用项目')
            self.assertEqual((await self.snapshot())['items'], [])
            await button('创建固定地址').click()
            await page.locator('#confirm').click()
            await expect(page.locator('#access-alert')).to_contain_text('常用项目')
            await button('复制地址').click()
            await expect(button('已复制')).to_be_visible()
            value = await page.evaluate('window.copied')
            self.assertNotIn(value, await page.content())
            self.assertNotIn(value, await page.locator('.dp-addr-root').inner_text())
            self.assertRegex(urlsplit(value).path, r'^/work/[a-zA-Z0-9_-]{43}$')
            url = self.edge + urlsplit(value).path
            self.assertEqual((await self.call_at(url, 'read_text', path='hello.txt'))['text'], 'new-primary')
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await page.get_by_role('switch', name='暂停固定地址 常用项目').click()
            await expect(page.locator('#access-alert')).to_be_hidden()
            await self.rpc('tools/list', url=url, status=404)
            await page.get_by_role('switch', name='启用固定地址 常用项目').click()
            await page.locator('#confirm').click()
            await expect(page.locator('.dp-addr-row--active')).to_be_visible()
            self.assertFalse((await self.snapshot())['items'][0]['full'])
            await button('关闭全部公网').click()
            await page.locator('#confirm').click()
            await expect(page.locator('.dp-addr-row--paused')).to_be_visible()
            self.assertEqual(errors, [])
            await browser.close()

    async def test_old_path_after_gateway_restart(self):
        await self.api('tools', allowed=['read_text'])
        uid, url = await self.create('long-lived', policy='auto', mode='full', remember=True)
        _, manual = await self.create('manual')
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 10)
        self.hub = Hub(Store(self.store.path), self.hub.base)
        sockets = [bind(0) for _ in range(3)]
        self.edge = f'http://127.0.0.1:{sockets[2].getsockname()[1]}'
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, sockets, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        for _ in range(100):
            if uid in self.hub.addresses.active:
                break
            await asyncio.sleep(.03)
        self.assertIn(uid, self.hub.addresses.active)
        self.assertFalse(self.hub.addresses.active[uid].full)
        result = await self.call_at(self.edge + urlsplit(url).path, 'read_text', path='hello.txt')
        self.assertEqual(result['text'], 'hello\r\n')
        await self.rpc('tools/list', url=self.edge + urlsplit(manual).path, status=404)

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_review_named_address_and_revoke(self):
        from playwright.async_api import async_playwright, expect
        await self.api('tools', allowed=['read_text', 'write_text'])
        uid, url = await self.create('writer')
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page()
            page.set_default_timeout(8000)
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            for text in ['first', 'revoked']:
                task = asyncio.create_task(self.call_at(url, 'write_text', path='new.txt', text=text))
                try:
                    await page.locator('#service-sections [data-op=review]').first.click()
                    await expect(page.locator('#modal-title')).to_contain_text('固定地址「开发助手」')
                    await expect(page.locator('#file-diff')).to_contain_text(text)
                    if text == 'first':
                        await page.locator('#approve').click()
                        self.assertEqual((await asyncio.wait_for(task, 4))['status'], 'completed')
                    else:
                        await self.change('pause', uid)
                        self.assertIn('error', await asyncio.wait_for(task, 4))
                    await expect(page.locator('#dialog')).to_be_hidden()
                    self.assertEqual((self.root / 'new.txt').read_bytes(), b'first')
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await browser.close()

    async def test_repeat_pause_invalidates_an_outstanding_resume(self):
        uid, url = await self.create('toggle')
        await self.change('pause', uid)
        review = await self.change('resume', uid)
        await self.change('pause', uid)
        await self.change('confirm', ticket=review['ticket'], acknowledge=True, status=409)
        self.assertEqual((await self.snapshot())['items'][0]['phase'], 'paused')
        self.assertNotIn(uid, self.hub.addresses.active)
        await self.rpc('tools/list', url=url, status=404)

    async def test_creation_review_does_not_survive_permission_or_process_cycle(self):
        await self.api('tools', allowed=['read_text'])
        fields = self.fields('new')
        review = await self.change('create', **fields)
        await self.api('tools', allowed=['search_text'])
        await self.api('tools', allowed=['read_text'])
        await self.change('confirm', ticket=review['ticket'], acknowledge=True, status=409)
        review = await self.change('create', **fields)
        await self.api('restart')
        await self.change('confirm', ticket=review['ticket'], acknowledge=True, status=409)
        self.assertFalse(self.hub.addresses.active)

    async def test_failed_address_edit_keeps_previous_route_and_permit(self):
        uid, url = await self.create('daily', policy='auto')
        before = await self.snapshot()
        review = await self.change('edit', uid, **self.fields('edited', policy='auto'))
        data = dict(action='confirm', revision=before['revision'], ticket=review['ticket'], acknowledge=True)
        with patch.object(self.store, 'save', side_effect=OSError()):
            with self.assertRaises(OSError):
                await self.hub.addresses.action(data)
        self.assertEqual(await self.snapshot(), before)
        self.assertTrue(await self.list_at(url))
        await self.change('confirm', ticket=review['ticket'], acknowledge=True, status=409)
        cold = Hub(Store(self.store.path), self.hub.base)
        try:
            await cold.backends[self.sid].start()
            await cold.addresses.restore()
            self.assertEqual(cold.addresses.snapshot()['items'][0]['phase'], 'active')
        finally:
            await cold.close()

    async def test_unavailable_secondary_survives_cold_start_switch_and_rejoin(self):
        other = (await self.api('add-folder', path=str(temporary(self))))['id']
        uid, url = await self.create('pair', workspaces=[self.sid, other], policy='auto')
        await self.api('stop')
        self.assertEqual((await self.snapshot())['items'][0]['phase'], 'paused')
        await self.commit('edit', uid, **self.fields('pair', workspaces=[other, self.sid], policy='auto'))
        await self.commit('resume', uid)
        self.assertEqual((await self.call_at(url, 'list_workspaces'))['primary'], other)
        cold = Hub(Store(self.store.path), self.hub.base)
        try:
            await cold.backends[other].start()
            await cold.addresses.restore()
            route = cold.addresses.active[uid]
            self.assertEqual(list(route.links), [other])
            await cold.backends[self.sid].action('start', {})
            self.assertEqual(list(route.links), [other, self.sid])
        finally:
            await cold.close()

    async def test_secondary_restart_preserves_primary_approval_and_checkpoint(self):
        other = (await self.api('add-folder', path=str(temporary(self))))['id']
        await self.api('tools', allowed=['read_text', 'write_text', 'task_checkpoint'])
        uid, url = await self.create('approval', workspaces=[self.sid, other])
        await self.call_at(url, 'task_checkpoint', expected_revision=0, note='keep')
        request = asyncio.create_task(self.call_at(url, 'write_text', path='new.txt', text='waiting'))
        try:
            for _ in range(60):
                if self.backend.workspace.pending:
                    break
                await asyncio.sleep(.04)
            self.assertTrue(self.backend.workspace.pending)
            route = self.hub.addresses.active[uid]
            old_link = route.links[other]
            await self.api('restart', sid=other)
            self.assertFalse(old_link.valid(self.hub.backends[other]))
            self.assertTrue(self.backend.workspace.pending)
            self.assertEqual((await self.call_at(url, 'task_checkpoint'))['note'], 'keep')
            await self.change('pause', uid)
            self.assertIn('error', await asyncio.wait_for(request, 3))
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)

    async def test_delete_workspace_is_scoped_and_leaves_project_files(self):
        other = (await self.api('add-folder', path=str(temporary(self))))['id']
        first, a = await self.create('main', workspaces=[self.sid, other])
        second, b = await self.create('second', workspaces=[other, self.sid], policy='auto')
        await self.api('remove', stop_first=True, tools_revision=self.backend.tools_revision + 1, status=409)
        self.assertTrue(await self.list_at(a))
        await self.api('remove', stop_first=True, tools_revision=self.backend.tools_revision)
        self.assertNotIn(self.sid, self.hub.backends)
        self.assertEqual((self.root / 'hello.txt').read_bytes(), self.original)
        await self.rpc('tools/list', url=a, status=404)
        self.assertEqual((await self.call_at(b, 'list_workspaces'))['primary'], other)
        cold = Hub(Store(self.store.path), self.hub.base)
        try:
            self.assertTrue(cold.addresses.items[first].paused)
            self.assertEqual(cold.addresses.items[second].workspaces, (other,))
            await cold.backends[other].start()
            await cold.addresses.restore()
            self.assertEqual(set(cold.addresses.active), {second})
        finally:
            await cold.close()

    async def test_delete_skill_and_mcp_detaches_only_selected_resource(self):
        await self.api('start', sid='demo')
        lib = self.hub.library
        await lib.update(dict(revision=lib.revision, action='import', text='---\nname: first\ndescription: Test\n---\nBody'))
        uid, url = await self.create('combined', services=['demo'], skills=['first'], policy='auto')
        only, solo = await self.create('solo', workspaces=[], skills=['first'])
        with patch.object(self.store, 'save', side_effect=OSError()):
            with self.assertRaises(OSError):
                await lib.update(dict(revision=lib.revision, action='remove', key='skill:first'))
        self.assertIn('first', lib.settings.skills)
        self.assertEqual(len(await self.list_at(solo)), 2)
        await lib.update(dict(revision=lib.revision, action='remove', key='skill:first'))
        self.assertNotIn('list_skills', [t['name'] for t in await self.list_at(url)])
        await self.rpc('tools/list', url=solo, status=404)
        await self.change('resume', only, status=409)
        await self.api('remove', sid='demo', stop_first=True, tools_revision=self.hub.backends['demo'].tools_revision)
        self.assertEqual((await self.call_at(url, 'read_text', path='hello.txt'))['text'], 'hello\r\n')
        records = Hub(Store(self.store.path), self.hub.base).addresses.items
        self.assertFalse(records[uid].services or records[uid].skills)
        self.assertTrue(records[only].paused)
        self.assertFalse(records[only].skills)
        await self.commit('edit', only, **self.fields('solo'))
        await self.commit('resume', only)
        self.assertTrue(await self.list_at(solo))

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_delete_and_skill_navigation(self):
        from playwright.async_api import async_playwright, expect
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 320, 'height': 760})
            page.set_default_timeout(5000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            await page.goto(self.panel + '/#' + ticket)
            button = lambda label: page.get_by_role('button', name=label, exact=True)
            await button('Skill').click()
            await expect(page.locator('.dp-library-group-title', has_text='MCP')).to_have_count(0)
            await page.locator('.dp-library-textarea').fill('---\nname: notes\ndescription: Test\n---\nBody')
            await button('导入 Skill').click()
            await button('删除 Skill notes').click()
            await page.locator('.dp-library-confirm button').last.click()
            await expect(button('删除 Skill notes')).to_have_count(0)
            self.assertFalse(self.hub.library.settings.skills)
            for tab, sid, label in [('MCP 服务', 'demo', '删除服务'), ('本地工作区', self.sid, '删除工作区')]:
                await button(tab).click()
                article = page.locator(f'article[data-sid="{sid}"]')
                row = article.locator('button.row')
                if await row.get_attribute('aria-expanded') != 'true':
                    await row.click()
                delete = article.get_by_role('button', name=label, exact=True)
                self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
                await delete.click()
                await page.keyboard.press('Escape')
                self.assertIn(sid, self.hub.backends)
                await delete.click()
                await page.locator('#confirm').click()
                await expect(article).to_have_count(0)
            self.assertTrue((self.root / 'hello.txt').is_file())
            self.assertFalse(errors)
            await browser.close()

    async def test_mcp_restart_rejects_stale_queue_and_changed_manifest(self):
        await self.api('start', sid='demo')
        leaf = self.hub.backends['demo']
        uid, url = await self.create('lifecycle', services=['demo'])
        route = self.hub.addresses.active[uid]
        tool = next(name for name, (_, original) in route.upstream.items() if original == 'get_courses')
        async with leaf.serial:
            queued = asyncio.create_task(route.call(tool, {}))
            await asyncio.sleep(0)
            self.assertFalse(queued.done())
            await self.api('restart', sid='demo')
        self.assertTrue((await asyncio.wait_for(queued, 3)).isError)
        self.assertNotIn('error', await self.call_at(url, tool))
        discover = leaf.discover

        async def changed(session):
            tools = await discover(session)
            tools['get_courses'] = tools['get_courses'].model_copy(update={'description': 'New manifest'})
            return tools

        with patch.object(leaf, 'discover', changed):
            await self.api('restart', sid='demo')
        item = (await self.snapshot())['items'][0]
        self.assertEqual((item['phase'], item['unavailable']), ('active', ['demo']))
        self.assertNotIn(tool, [t['name'] for t in await self.list_at(url)])
        self.assertIn('error', await self.call_at(url, tool))
        self.assertEqual((await self.call_at(url, 'list_workspaces'))['primary'], self.sid)
        await self.commit('edit', uid, **self.fields('lifecycle', services=['demo']))
        self.assertNotIn('error', await self.call_at(url, tool))

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_optional_service_starts_without_second_stop_prompt(self):
        from playwright.async_api import async_playwright, expect
        await self.api('start', sid='demo')
        _, url = await self.create('linked', services=['demo'])
        original = await self.list_at(url)
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 320, 'height': 760})
            page.set_default_timeout(5000)
            await page.goto(self.panel + '/#' + ticket)
            button = lambda label: page.get_by_role('button', name=label, exact=True)
            row = page.locator('article[data-sid="demo"]')
            await button('MCP 服务').click()
            await row.locator('.dp-svc-quick-btn--stop').click()
            await expect(page.locator('#dialog')).to_contain_text('保持启用')
            await page.locator('#confirm').click()
            await expect(row.locator('.dp-svc-quick-btn--start')).to_be_visible()
            await button('固定地址').click()
            await expect(page.get_by_text('1 项资源暂不可用')).to_be_visible()
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await button('MCP 服务').click()
            await row.locator('.dp-svc-quick-btn--start').click()
            await expect(row.locator('.dp-svc-quick-btn--stop')).to_be_visible(timeout=6500)
            await expect(page.locator('#dialog')).to_be_hidden()
            await button('固定地址').click()
            await expect(page.get_by_text('1 项资源暂不可用')).to_have_count(0)
            self.assertEqual(await self.list_at(url), original)
            await browser.close()

    async def test_legacy_address_keeps_url_after_verified_start_and_optional_stop(self):
        import base64
        from dataclasses import asdict
        import win32crypt
        from gateway.config import digest
        from gateway.fixed import identity, write_permit

        await self.api('start', sid='demo')
        uid, _ = await self.create('existing', services=['demo'], policy='auto')
        registry = self.hub.addresses
        route = registry.active[uid]
        # Records created before independent resource grants had one hash and no bindings.
        record = asdict(route.item)
        record.pop('bindings')
        targets = [(self.backend, route.links[self.sid].tools), route.services['demo']]
        record['scope'] = digest([[identity(b), {n: b.tools[n].model_dump(mode='json') for n in names}]
                                  for b, names in targets] + [{}])
        blob = win32crypt.CryptProtectData(json.dumps(record).encode(), None, None, None, None, 1)
        cipher = base64.b64encode(blob).decode('ascii')
        registry.saved[uid] = cipher
        write_permit(registry.marker(uid), cipher)
        self.store.save()
        cold = Hub(Store(self.store.path), self.hub.base)
        try:
            await cold.backends[self.sid].start()
            await cold.addresses.restore()
            self.assertNotIn(uid, cold.addresses.active)
            await cold.backends['demo'].action('start', {})
            restored = cold.addresses.lookup(record['slug'], record['key'])
            self.assertIsNotNone(restored)
            self.assertEqual(len(restored.item.bindings), 2)
            await cold.backends['demo'].action('stop', {})
            self.assertIs(cold.addresses.lookup(record['slug'], record['key']), restored)
            self.assertFalse(restored.upstream)
            self.assertIn('read_text', restored.tools)
        finally:
            await cold.close()
