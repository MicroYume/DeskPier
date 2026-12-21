"""A real panel -> library -> MCP round trip, with only synthetic local Skill folders."""
import asyncio
import json
import os
import secrets
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from gateway.config import Store, UserError
from gateway.skills import read_skill

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
else:
    from test_workspace_draft_mcp import WorkspaceRpc, temporary


DOC = '---\nname: local-example\nmetadata:\n  version: "1"\ndescription: >-\n  本机测试\n  示例\nallowed-tools: shell\n---\nRead references/note.txt and run scripts/main.py.'
SCRIPT = '''import sys
from pathlib import Path
import helper
from shared import number
text = (Path(__file__).parents[1] / 'references' / 'note.txt').read_text('utf8')
Path('proof.txt').write_text(sys.argv[1], 'utf8')
print(text, helper.double(number), sys.argv[1])
'''


def sample(root):
    folder = root / '中文 样本'
    (folder / 'scripts').mkdir(parents=True)
    (folder / 'references').mkdir()
    (folder / 'SKILL.md').write_bytes(DOC.encode('utf8'))
    (folder / 'scripts' / 'main.py').write_text(SCRIPT, 'utf8')
    (folder / 'scripts' / 'helper.py').write_text('def double(n): return n * 2', 'utf8')
    (folder / 'shared.py').write_text('number = 21', 'utf8')
    (folder / 'references' / 'note.txt').write_text('only-in-package', 'utf8')
    (folder / '.env').write_text('must-not-be-included', 'utf8')
    return folder


@unittest.skipUnless(os.name == 'nt', 'Windows DPAPI + process jobs')
class LocalSkills(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def lib(self, action, status=200, **params):
        revision = (await self.api('state'))['library']['revision']
        r = await self.client.post(self.panel + '/api/library', json=dict(action=action, revision=revision, **params),
                                   headers={'Authorization': 'Bearer ' + self.hub.admin_token})
        self.assertEqual(r.status_code, status, r.text[:300])
        return r.json()

    async def install(self):
        folder = sample(temporary(self))
        scan = await self.lib('scan-local', path=str(folder.parent))
        self.assertNotIn(str(folder), str(scan))
        self.assertNotIn('only-in-package', str(scan))
        item, = scan['items']
        self.assertIn('scripts/main.py', item['scripts'])
        self.assertIn('references/note.txt', item['files'])
        self.assertNotIn('.env', str(item))
        await self.lib('import-local', ticket=scan['ticket'], ids=[item['id']])
        (folder / 'scripts' / 'main.py').write_text('raise AssertionError', 'utf8')
        return folder

    async def address(self, slug, *, skills=True, shell=True, mode='ask'):
        async def action(op, **data):
            rev = (await self.api('state'))['addresses']['revision']
            return await self.api('address', id=None, action=op, revision=rev, **data)
        review = await action('create', name='样例', slug=slug, workspaces=[self.sid] if shell else [], services=[],
                              skills=['local-example'] if skills else [], policy='manual', remember=False,
                              mode=mode)
        item = await action('confirm', ticket=review['ticket'], acknowledge=True)
        rev = (await self.api('state'))['addresses']['revision']
        url = await self.api('address', id=item['id'], action='copy', revision=rev)
        return self.edge + urlsplit(url['value']).path

    async def test_package_reload_and_access(self):
        folder = await self.install()
        state = await self.api('state')
        self.assertFalse(state['library']['skills'][0]['enabled'])
        for view in (str(state), self.store.path.read_text('utf8')):
            for secret in ('only-in-package', str(folder), 'scripts/main.py', 'must-not-be-included'):
                self.assertNotIn(secret, view)
        record = Store(self.store.path).settings.library.skills['local-example']
        self.assertEqual(read_skill(record), DOC)
        await self.api('tools', allowed=['read_text', 'request_shell'])
        docs = await self.address('just-docs', shell=False)
        other = await self.address('no-skill', skills=False)
        self.assertNotIn('run_skill_script', [t['name'] for t in await self.list_at(docs)])
        self.assertNotIn('run_skill_script', [t['name'] for t in await self.list_at(other)])
        index = await self.call_at(docs, 'list_skills')
        self.assertIn('scripts/main.py', str(index))
        for url, path, ok in [(docs, 'references/note.txt', True), (docs, '.env', False),
                              (docs, '../hello.txt', False), (other, 'references/note.txt', False)]:
            result = await self.rpc('tools/call', dict(name='read_skill_file', arguments={
                'name': 'local-example', 'path': path}), url=url)
            self.assertEqual(bool(result.get('isError')), not ok)
            self.assertEqual('only-in-package' in str(result), ok)

    async def test_atomic_snapshot_conflicts(self):
        root = temporary(self)
        folder = sample(root)
        b = root / 'b'
        b.mkdir()
        (b / 'SKILL.md').write_text(DOC.replace('local-example', 'second'), 'utf8')
        scan = await self.lib('scan-local', path=str(root))
        self.assertEqual(len(scan['items']), 2)
        (folder / 'shared.py').write_text('number = 42', 'utf8')
        await self.lib('import-local', status=409, ids=[i['id'] for i in scan['items']], ticket=scan['ticket'])
        self.assertEqual((await self.api('state'))['library']['skills'], [])
        scan = await self.lib('scan-local', path=str(folder))
        item, = scan['items']
        await self.lib('import-local', status=409, ids=['unknown'], ticket=scan['ticket'])
        await self.lib('import-local', status=409, ids=[item['id']], ticket='invalid')
        for path in ('./here', r'\\server\share', str(root / '..' / 'other')):
            await self.lib('scan-local', path=path, status=409)

    async def script(self, url, **changes):
        args = dict(name='local-example', script='scripts/main.py', args=['data'])
        args.update(changes)
        response = await self.rpc('tools/call', {'name': 'run_skill_script', 'arguments': args}, url=url)
        if response.get('isError'):
            return {'error': response['content'][0]['text']}
        return json.loads(response['content'][0]['text'])

    async def pending(self):
        for _ in range(100):
            ws = next(b for b in (await self.api('state'))['servers'] if b['id'] == self.sid)['workspace']
            if ws['pending']:
                return ws['pending'][0]['id']
            await asyncio.sleep(.02)
        self.fail('missing pending Python review')

    async def test_script_approval_and_per_address_revocation(self):
        await self.install()
        await self.api('tools', allowed=['read_text', 'request_shell'])
        url = await self.address('scripts')
        self.assertIn('run_skill_script', [t['name'] for t in await self.list_at(url)])
        for invalid in [dict(script='../shared.py'), dict(script='references/note.txt'), dict(args='one'),
                        dict(command='not-an-option'), dict(name='unknown')]:
            self.assertIn('error', await self.script(url, **invalid))
        proof = self.root / 'proof.txt'
        task = asyncio.create_task(self.script(url))
        key = await self.pending()
        self.assertFalse(proof.exists())
        await self.api('reject', request_id=key)
        self.assertEqual((await task)['status'], 'rejected')
        self.assertFalse(proof.exists())
        arg = '中文 " ; $x &' + secrets.token_hex(5)
        task = asyncio.create_task(self.script(url, args=[arg]))
        key = await self.pending()
        review = await self.api('review', request_id=key)
        self.assertIn('scripts/main.py', review['diff'])
        self.assertFalse(proof.exists())
        await self.api('approve-shell', request_id=key, confirm=review['confirm'], acknowledge=True, share_output=True)
        done = await task
        self.assertEqual(done['exit_code'], 0, done)
        self.assertIn('only-in-package 42 ' + arg, done['output'])
        self.assertEqual(proof.read_text('utf8'), arg)
        task = asyncio.create_task(self.script(url))
        key = await self.pending()
        ticket = (await self.api('review', request_id=key))['confirm']
        await self.lib('remove', key='skill:local-example')
        await self.api('approve-shell', status=409, request_id=key, confirm=ticket, acknowledge=True, share_output=True)
        self.assertIn('error', await task)
        self.assertEqual(proof.read_text('utf8'), arg)

    async def test_full_and_workspace_inheritance(self):
        await self.install()
        await self.lib('set', key='skill:local-example', mode='on')
        self.assertNotIn('run_skill_script', [t['name'] for t in (await self.rpc('tools/list', local=True))['tools']])
        await self.api('tools', allowed=['read_text', 'request_shell'])
        self.assertIn('run_skill_script', [t['name'] for t in (await self.rpc('tools/list', local=True))['tools']])
        url = await self.address('full-python', mode='full')
        done = await self.script(url, args=['xyz'])
        self.assertEqual(done['status'], 'completed', done)
        self.assertIn('only-in-package 42 xyz', done['output'])
        await self.lib('set', key='skill:local-example', workspace=self.sid, mode='off')
        self.assertNotIn('run_skill_script', [t['name'] for t in (await self.rpc('tools/list', local=True))['tools']])
        self.assertEqual((await self.script(url))['exit_code'], 0)

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_scan_select_import_review_and_approve(self):
        from playwright.async_api import async_playwright, expect
        folder = sample(temporary(self))
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 320, 'height': 820})
            page.set_default_timeout(6500)
            await page.goto(self.panel + '/#' + ticket)
            await page.get_by_role('button', name='Skill', exact=True).click()
            panel = page.locator('.dp-local-root')
            await expect(panel).to_be_visible()
            self.assertIsNone(self.hub.library.imports.ticket)
            await panel.locator('.dp-local-path-form input').fill(str(folder.parent))
            await panel.get_by_role('button', name='扫描指定目录').click()
            await panel.locator('.dp-local-preview-toggle').click()
            await expect(panel).to_contain_text('scripts/main.py')
            await panel.get_by_role('checkbox', name='选择 Skill local-example').check()
            await panel.get_by_role('button', name='导入所选').click()
            self.assertTrue(await panel.evaluate('(e)=>e.scrollWidth <= e.clientWidth + 1'))
            self.assertFalse(await page.evaluate('document.documentElement.scrollWidth > innerWidth'))
            await panel.get_by_role('button', name='确认导入').click()
            row = page.locator('.dp-library-item').filter(has_text='local-example')
            await expect(row).to_contain_text('含 Python 脚本')
            await expect(row).to_contain_text('已关闭')
            await self.api('tools', allowed=['read_text', 'request_shell'])
            url = await self.address('web-run')
            await page.get_by_role('button', name='连接总览', exact=True).click()
            await self.expand_workspace(page)
            task = asyncio.create_task(self.script(url, args=['<b>literal</b>']))
            try:
                await page.locator('[data-op=review]').click()
                await expect(page.locator('#dialog')).to_contain_text('核对 Python Skill')
                await expect(page.locator('#file-diff')).to_contain_text('<b>literal</b>')
                await expect(page.locator('#file-diff b')).to_have_count(0)
                await expect(page.locator('#python-entry')).to_contain_text('import helper')
                await page.locator('#approve-output').click()
                done = await task
                self.assertEqual(done['exit_code'], 0, done)
                self.assertIn('only-in-package 42 <b>literal</b>', done['output'])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await browser.close()

    async def test_package_in_hybrid_standard_draft_and_aggregate(self):
        await self.install()
        await self.lib('set', key='skill:local-example', mode='on')
        tools = ['read_text', 'write_text', 'edit_text', 'request_shell']
        for mode in ('hybrid', 'standard', 'draft'):
            issued, url, _ = await self.issue(mode=mode, tools=tools)
            names = {t['name'] for t in await self.list_at(url)}
            if mode == 'draft':
                self.assertEqual(names, set(tools[:3]))
                self.assertIn('error', await self.script(url))
            else:
                self.assertTrue({'list_skills', 'read_skill_file', 'run_skill_script'} <= names)
                result = await self.rpc('tools/call', {'name': 'read_skill_file', 'arguments': {
                    'name': 'local-example', 'path': 'references/note.txt'}}, url=url)
                self.assertEqual(result['content'][0]['text'], 'only-in-package')
                request = await self.script(url, args=[mode])
                self.assertEqual(request['status'], 'pending', request)
                key = request['request_id']
                review = await self.api('review', request_id=key)
                await self.api('approve-shell', request_id=key, confirm=review['confirm'],
                               acknowledge=True, share_output=True)
                for _ in range(100):
                    finished = await self.call_at(url, 'request_status', request_id=key)
                    if finished.get('status') != 'running':
                        break
                    await asyncio.sleep(.04)
                self.assertEqual(finished.get('exit_code'), 0, finished)
                self.assertEqual((self.root / 'proof.txt').read_text('utf8'), mode)
            await self.api('workspace-revoke', nonce=issued['nonce'])
        sid = (await self.lib('create'))['id']
        backend = self.hub.backends[sid]
        await self.api('public', sid=sid, confirm=backend.allowed())
        issued = await self.api('workspace-link', sid=sid, confirm=backend.allowed())
        url = self.edge + urlsplit(issued['value']).path
        self.assertEqual({t['name'] for t in await self.list_at(url)},
                         {'list_skills', 'read_skill', 'read_skill_file'})
        await self.api('workspace-approve', sid=sid, confirm=backend.allowed(), nonce=issued['nonce'])
        self.assertIn('error', await self.script(url))
        self.assertIn('scripts/main.py', str(await self.call_at(url, 'list_skills')))

    async def test_default_roots_duplicates_expiry_and_single_use(self):
        home = temporary(self)
        sample(home / '.codex/skills')
        sample(home / '.agents/skills')
        variables = {'CODEX_HOME': '', 'CLAUDE_CONFIG_DIR': '', 'XDG_CONFIG_HOME': ''}
        with patch.dict(os.environ, variables), patch('gateway.skill_discovery.Path.home', return_value=home):
            scan = await self.lib('scan-local')
            self.assertEqual({i['source'].split(' · ')[0] for i in scan['items']}, {'Codex', 'Agents'})
            ids = [i['id'] for i in scan['items']]
            self.assertEqual(len(ids), 2)
            await self.lib('import-local', status=409, ticket=scan['ticket'], ids=ids)
            self.assertEqual((await self.api('state'))['library']['skills'], [])
            scan = await self.lib('scan-local')
            one = dict(ticket=scan['ticket'], ids=[scan['items'][0]['id']])
            with patch('gateway.skill_discovery.monotonic', return_value=10**12):
                await self.lib('import-local', status=409, **one)
            self.assertIsNone(self.hub.library.imports.ticket)
            scan = await self.lib('scan-local')
            one = dict(ticket=scan['ticket'], ids=[scan['items'][0]['id']])
            await self.lib('import-local', **one)
            await self.lib('import-local', status=409, **one)
            scan = await self.lib('scan-local')
            self.assertEqual([i['installed'] for i in scan['items']], [True, True])
            await self.lib('import-local', status=409, ticket=scan['ticket'], ids=[scan['items'][1]['id']])

    async def test_scan_skips_private_oversized_and_linked_sources(self):
        import _winapi
        from gateway.skill_packages import FILE_LIMIT, unpack
        root = temporary(self)
        folder = sample(root)
        for name in ('credentials.json', 'token.json', 'priv.key', 'service-account.json', '.env.dev'):
            (folder / name).write_text('NOT-EXPORTED', 'utf8')
        outside = sample(temporary(self))
        _winapi.CreateJunction(str(outside), str(root / 'linked'))
        for name in ['hardlinked', 'nested', 'malformed', 'oversized']:
            candidate = root / name
            candidate.mkdir()
            (candidate / 'SKILL.md').write_text(DOC.replace('local-example', name), 'utf8')
        (root / 'hardlinked/secret.txt').hardlink_to(outside / 'shared.py')
        _winapi.CreateJunction(str(outside), str(root / 'nested/assets'))
        (root / 'malformed/SKILL.md').write_text('---\nname: private', 'utf8')
        (root / 'oversized/main.py').write_bytes(b'x' * (FILE_LIMIT + 1))
        scan = await self.lib('scan-local', path=str(root))
        item, = scan['items']
        self.assertEqual(item['name'], 'local-example')
        self.assertEqual(scan['skipped'], 5)
        await self.lib('import-local', ticket=scan['ticket'], ids=[item['id']])
        record = self.store.settings.library.skills['local-example']
        self.assertNotIn(b'NOT-EXPORTED', b''.join(unpack(record).files.values()))
        for altered in (dict(record, name='other'), dict(record, description='changed'),
                        dict(record, sealed=record['sealed'][:-12])):
            with self.assertRaises(UserError):
                read_skill(altered)

    async def test_auto_review_and_revoke_running_python(self):
        folder = sample(temporary(self))
        (folder / 'scripts/main.py').write_text(
            "from pathlib import Path; import time; Path('started').touch(); "
            "print('private-output', flush=True); time.sleep(10); Path('late').touch()", 'utf8')
        scan = await self.lib('scan-local', path=str(folder))
        await self.lib('import-local', ticket=scan['ticket'], ids=[scan['items'][0]['id']])
        await self.api('tools', allowed=['request_shell'])
        url = await self.address('review-and-stop', mode='auto')
        task = asyncio.create_task(self.script(url))
        try:
            key = await self.pending()
            self.assertFalse((self.root / 'started').exists())
            review = await self.api('review', request_id=key)
            await self.api('approve-shell', request_id=key, confirm=review['confirm'], acknowledge=True, share_output=True)
            for _ in range(100):
                if (self.root / 'started').exists():
                    break
                await asyncio.sleep(.03)
            self.assertTrue((self.root / 'started').exists())
            job = self.backend.workspace.job
            self.assertIsNotNone(job)
            await self.lib('remove', key='skill:local-example')
            await asyncio.wait_for(job.task, 4)
            self.assertTrue(job.cancel.is_set())
            self.assertIsNone(self.backend.workspace.job)
            self.assertNotIn(key, self.backend.workspace.results)
            response = await asyncio.wait_for(task, 4)
            self.assertIn('error', response)
            self.assertNotIn('private-output', str(response))
            self.assertFalse((self.root / 'late').exists())
            self.assertNotIn('run_skill_script', [t['name'] for t in await self.list_at(url)])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_removing_package_during_file_read_discards_late_output(self):
        from gateway.skills import skill_call
        await self.install()
        await self.api('tools', allowed=['read_text'])
        url = await self.address('inflight')
        entered, release = threading.Event(), threading.Event()

        def slow_read(*args):
            result = skill_call(*args)
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test did not release reader')
            return result

        with patch('gateway.address_route.skill_call', side_effect=slow_read):
            task = asyncio.create_task(self.rpc('tools/call', {'name': 'read_skill_file', 'arguments': {
                'name': 'local-example', 'path': 'references/note.txt'}}, url=url))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                await self.lib('remove', key='skill:local-example')
            finally:
                release.set()
                response = await asyncio.wait_for(task, 4)
        self.assertTrue(response['isError'])
        self.assertNotIn('only-in-package', str(response))
        self.assertEqual((await self.call_at(url, 'read_text', path='hello.txt'))['text'], 'hello\r\n')
