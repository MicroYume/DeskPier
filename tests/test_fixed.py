"""Saved capabilities: exercise actual loopback requests across cold starts, without Funnel."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from gateway.config import Store
from gateway.runtime import Hub
from gateway.server import bind, serve
from gateway.tunnel import Tunnel
from tests.test_workspace_draft_mcp import WorkspaceRpc, temporary


@unittest.skipUnless(os.name == 'nt', 'requires Windows DPAPI')
class Fixed(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def current(self, sid=None):
        state = await self.api('state')
        return next(x for x in state['servers'] if x['id'] == (sid or self.sid))

    async def op(self, op, sid=None, status=200, **kwargs):
        data = (await self.current(sid))['fixed']
        params = dict(revision=data['revision'], confirm=data['tools'], base=self.hub.base)
        params.update(kwargs)
        return await self.api('fixed-' + op, sid=sid, status=status, **params)

    async def create(self, policy='auto', approve=True, tools=('read_text',)):
        await self.api('tools', allowed=list(tools))
        value = (await self.op('create', policy=policy))['value']
        self.path = urlsplit(value).path
        self.assertEqual((await self.current())['fixed']['phase'], 'waiting')
        self.assertNotIn(self.path.split('/')[-1], self.store.path.read_text('utf8'))
        self.assertNotIn(self.path.split('/')[-1], json.dumps(await self.api('state')))
        await self.op('approve', status=409)
        self.assertIn('error', await self.read())
        await self.list_at(self.url)
        if approve:
            await self.op('approve')
            self.assertEqual((await self.read())['text'], 'hello\r\n')

    @property
    def url(self):
        return self.edge + self.path

    async def read(self):
        return await self.call_at(self.url, 'read_text', path='hello.txt')

    async def restart(self, *, base=None, tunnel=False):
        old = self.hub
        await self.api('shutdown')
        await asyncio.wait_for(self.task, 20)
        self.store = Store(self.store.path)
        self.hub = Hub(self.store, base or old.base)
        if tunnel:
            self.hub.tunnel = Tunnel(self.hub)
        socks = [bind(0) for _ in range(3)]
        self.local, self.panel, self.edge = [f'http://127.0.0.1:{s.getsockname()[1]}' for s in socks]
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, socks, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        await asyncio.wait_for(self.hub.fixed.ready.wait(), 8)

    async def missing(self):
        await self.rpc('tools/list', url=self.url, status=404)

    async def test_restore_auto_fresh_grant_and_no_elevation_or_drafts(self):
        await self.create(tools=('read_text', 'write_text', 'edit_text', 'request_shell', 'request_status'))
        b = await self.current()
        old = self.backend.grant.workspace_link
        self.assertEqual(old.mode, 'hybrid')
        self.assertEqual((await self.call_at(self.url, 'write_text', path='hello.txt', text='new', expected_revision=0))['status'], 'drafted')
        await self.api('review-mode', mode='auto')
        with patch('gateway.tunnel.inspect_route', return_value=True) as inspected:
            await self.restart(tunnel=True)
            inspected.assert_called_once()
        now = await self.current()
        self.assertEqual(now['fixed']['phase'], 'active')
        self.assertEqual(now['workspace']['review_mode'], 'ask')
        self.assertNotEqual(old.nonce, now['workspace_link']['id'])
        self.assertFalse(self.backend.check(True, old))
        self.assertEqual((await self.read())['text'], 'hello\r\n')
        await self.op('pause', revision=b['fixed']['revision'], status=409)
        await self.op('pause')
        await self.restart()
        await self.missing()
        self.assertEqual((await self.current())['fixed']['phase'], 'paused')

    async def test_forward_and_explicit_shutdown_vs_emergency(self):
        await self.create('forward')
        await self.restart()
        self.assertEqual((await self.current())['fixed']['phase'], 'waiting')
        self.assertIn('error', await self.read())
        await self.op('approve')  # client can have a cached list
        self.assertIn('text', await self.read())
        await self.op('settings', policy='auto')
        await self.api('emergency-stop')
        await self.restart()
        await self.missing()
        await self.op('resume')
        self.assertIn('text', await self.read())
        await self.api('disconnect-all')
        await self.restart()
        await self.missing()

    async def test_unapproved_never_auto_activates_and_legacy_cannot_bypass(self):
        await self.create(approve=False)
        link = (await self.current())['workspace_link']
        await self.api('workspace-approve', nonce=link['id'], confirm=link['tools'], status=409)
        await self.api('pair', status=409)
        await self.restart()
        await self.missing()
        await self.op('resume')
        self.assertIn('error', await self.read())
        await self.list_at(self.url)
        await self.op('approve')
        await self.api('tools', allowed=['read_text', 'stat_path'])
        await self.restart()
        await self.missing()
        self.assertEqual((await self.current())['fixed']['phase'], 'changed')
        await self.op('resume', confirm=['read_text'], status=409)
        await self.op('resume')
        self.assertIn('text', await self.read())

    async def test_storage_failure_changed_host_and_corrupt_ciphertext(self):
        await self.create()
        prev = self.backend.spec.fixed
        with patch.object(self.store, 'save', side_effect=OSError('sensitive')):
            await self.op('reset', status=400)
        self.assertEqual(prev, self.backend.spec.fixed)
        self.assertIn('text', await self.read())
        await self.restart(base='https://another.ts.net:8443')
        self.assertEqual((await self.current())['fixed']['phase'], 'error')
        await self.op('resume', status=409)
        await self.op('copy', status=409)
        self.backend.spec.fixed = 'corrupt'
        self.store.save()
        await self.restart()
        self.assertEqual((await self.current())['fixed']['phase'], 'error')
        await self.op('forget')
        self.assertIsNone(self.backend.spec.fixed)

    async def test_switch_refuses_stale_or_busy_and_survives_restart(self):
        await self.create(tools=('read_text', 'write_text', 'edit_text'))
        root = temporary(self)
        (root / 'hello.txt').write_text('second', 'utf8')
        target = (await self.api('add-folder', path=str(root)))['id']
        await self.api('tools', sid=target, allowed=['read_text'])
        other = (await self.current(target))['fixed']
        args = dict(target=target, target_confirm=other['tools'], target_revision=other['revision'])
        await self.op('switch', **{**args, 'target_revision': 'old'}, status=409)
        await self.call_at(self.url, 'write_text', path='hello.txt', text='new', expected_revision=0)
        await self.op('switch', **args, status=409)
        self.assertEqual((await self.read())['text'], 'new')
        await self.call_at(self.url, 'write_text', path='hello.txt', text='hello\r\n', expected_revision=1)
        old = self.backend.grant.workspace_link
        await self.op('switch', **args)
        self.assertFalse(self.backend.check(True, old))
        self.assertFalse((await self.current())['fixed']['saved'])
        self.assertEqual((await self.read())['text'], 'second')
        await self.restart()
        self.assertEqual((await self.read())['text'], 'second')
        await self.op('reset', sid=target)
        await self.missing()

    async def test_isolated_stdio_and_aggregate_routes_with_changed_skills(self):
        await self.api('start', sid='demo')
        await self.api('tools', sid='demo', allowed=['echo'])

        async def library(action, **values):
            return await self.hub.library.update(dict(revision=self.hub.library.revision, action=action, **values))

        await library('set', key='mcp:demo', mode='on')
        await library('import', text='---\nname: sample\ndescription: Test only\n---\nInternal instructions')
        await library('set', key='skill:sample', mode='on')
        shared = (await library('create'))['id']
        urls = []
        for sid in ('demo', shared):
            value = (await self.op('create', sid=sid, policy='auto'))['value']
            urls.append(urlsplit(value).path)
            names = [t['name'] for t in await self.list_at(self.edge + urls[-1])]
            if sid == 'demo':
                self.assertEqual(names, ['echo'])
            else:
                self.assertIn('list_skills', names)
                alias = next(x for x in names if x.startswith('mcp_'))
                self.assertNotIn('echo', names)
            await self.op('approve', sid=sid, full_confirm='invalid', acknowledge=True, status=409)
            await self.op('approve', sid=sid)
        await self.restart()
        for path, name in zip(urls, ['echo', alias]):
            self.assertEqual((await self.call_at(self.edge + path, name, text='sample'))['text'], 'sample')
            self.assertIn('error', await self.call_at(self.edge + path, 'read_text', path='hello.txt'))
        await library('remove', key='skill:sample')
        await self.restart()
        await self.rpc('tools/list', url=self.edge + urls[1], status=404)
        self.assertEqual((await self.current(shared))['fixed']['phase'], 'changed')
        self.assertEqual((await self.call_at(self.edge + urls[0], 'echo', text='ok'))['text'], 'ok')

    async def test_full_access_does_not_follow_link_or_cold_start(self):
        await self.create(tools=('read_text', 'request_status', 'request_shell'))
        link = self.backend.fixed_link
        ticket = await self.api('full-review', nonce=link.nonce)
        await self.api('full-start', acknowledge=True, confirm=ticket['confirm'])
        self.assertTrue(self.backend.workspace.access.elevated(True, link))
        await self.restart()
        self.assertIsNone(self.backend.workspace.access.session_id)
        self.assertFalse(self.backend.workspace.access.elevated(True, self.backend.fixed_link))
        self.assertIn('text', await self.read())
        await self.op('pause')
        await self.op('resume')
        await self.api('full-review', nonce=link.nonce, status=409)

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_fixed_lifecycle_and_switch(self):
        from playwright.async_api import async_playwright, expect

        await self.api('tools', allowed=['read_text'])
        target = (await self.api('add-folder', path=str(temporary(self)), title='Second'))['id']
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 320, 'height': 720})
            page.set_default_timeout(6500)
            errors = []
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            await page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => { window.copied = text }}})")
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)

            def card(sid):
                return page.locator(f'article[data-sid="{sid}"] .dp-fixed-card')

            async def click(sid, label):
                await card(sid).get_by_role('button', name=label, exact=True).click()

            async def confirm():
                await page.locator('#confirm').click()

            await click(self.sid, '创建固定连接')
            await page.locator('#fixed-choice').select_option('auto')
            await confirm()
            await expect(page.locator('#modal-title')).to_have_text('固定地址已复制')
            value = await page.evaluate('window.copied')
            self.path = urlsplit(value).path
            self.assertRegex(self.path, r'^/session/[A-Za-z0-9_-]{43}$')
            self.assertNotIn(value, await page.content())
            await page.locator('#content [data-op="close"]').click()
            await expect(card(self.sid)).to_contain_text('等待 Gemini 读取清单')
            await expect(card(self.sid).get_by_role('button', name='允许本次访问')).to_have_count(0)
            await self.list_at(self.url)
            await click(self.sid, '允许本次访问')
            await confirm()
            await expect(card(self.sid)).to_contain_text('已生效')
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await expect(page.locator('[data-op="workspace-revoke"]')).to_have_count(0)
            await click(self.sid, '恢复设置')
            await page.locator('#fixed-choice').select_option('forward')
            await confirm()
            await expect(card(self.sid)).to_contain_text('启动恢复转发、要本机批准')
            await click(self.sid, '暂停连接')
            await confirm()
            await expect(card(self.sid)).to_contain_text('已暂停')
            await self.missing()
            await click(self.sid, '恢复连接')
            await confirm()
            await click(self.sid, '切换工作区')
            await expect(page.locator('#fixed-target')).to_contain_text('Second')
            await confirm()
            await expect(card(target)).to_contain_text('已生效')
            await click(target, '复制固定地址')
            await expect(page.locator('#dialog')).to_be_visible()
            self.assertTrue(await page.evaluate('v => window.copied === v', value))
            await page.locator('#content [data-op="close"]').click()
            await page.evaluate('() => { window.navigator.clipboard.writeText = async () => { throw Error() } }')
            await click(target, '复制固定地址')
            await expect(page.locator('#fixed-address')).to_have_value(value)
            await page.locator('#content [data-op="close"]').click()
            await expect(page.locator('#fixed-address')).to_have_count(0)
            await page.evaluate('() => { window.navigator.clipboard.writeText = async text => { window.copied = text } }')
            await click(target, '重置地址')
            await confirm()
            await expect(page.locator('#modal-title')).to_have_text('固定地址已复制')
            await self.missing()
            await page.locator('#content [data-op="close"]').click()
            await click(target, '删除固定连接')
            await confirm()
            await expect(card(target)).to_contain_text('未创建')
            self.assertFalse(errors)
            await browser.close()

    async def test_live_restart_and_failed_emergency_save_stay_closed(self):
        await self.create()
        await self.api('restart')
        self.assertIn('text', await self.read())
        with patch.object(self.store, 'save', side_effect=OSError('synthetic disk failure')):
            result = await self.api('emergency-stop')
        self.assertIn('warning', result)
        await self.missing()
        await self.restart()
        await self.missing()
        self.assertEqual((await self.current())['fixed']['phase'], 'paused')
        await self.op('resume')
        self.assertIn('text', await self.read())

    async def test_policy_rollback_and_disabled_autostart(self):
        from gateway.fixed import permit_path
        await self.create('forward')
        marker = permit_path(self.backend)
        previous = marker.read_bytes()
        with patch.object(self.store, 'save', side_effect=OSError('disk')):
            await self.op('settings', policy='auto', status=400)
        self.assertEqual(marker.read_bytes(), previous)
        await self.api('restart')
        self.assertEqual((await self.current())['fixed']['phase'], 'waiting')
        self.assertIn('error', await self.read())
        await self.op('approve')
        await self.api('autostart', enabled=False)
        self.assertEqual((await self.current())['fixed']['policy'], 'manual')
        self.assertFalse(marker.exists())
        await self.restart()
        self.assertEqual(self.backend.state, 'stopped')
        stale = (await self.current())['fixed']['revision']
        await self.api('start')
        await self.missing()
        await self.op('resume', revision=stale, status=409)
        await self.op('resume')
        self.assertIn('text', await self.read())

    async def test_slow_funnel_check_does_not_undo_emergency_stop(self):
        import threading
        await self.create()
        await self.op('pause')
        self.hub.tunnel = Tunnel(self.hub)
        checking, release = threading.Event(), threading.Event()

        def inspect(_base):
            checking.set()
            return release.wait(6)

        with patch('gateway.tunnel.inspect_route', side_effect=inspect), patch('gateway.tunnel.Foreground') as child:
            task = asyncio.create_task(self.op('resume', status=409))
            try:
                self.assertTrue(await asyncio.to_thread(checking.wait, 4))
                await self.api('emergency-stop')
            finally:
                release.set()
                await asyncio.wait_for(task, 6)
            child.assert_not_called()
        await self.missing()
        await self.restart()
        await self.missing()

    async def test_reset_retires_prior_automatic_permit_and_fresh_approval_required(self):
        from gateway.fixed import permit_path
        await self.create()
        old = self.backend.spec.fixed
        marker = permit_path(self.backend)
        self.assertTrue(marker.is_file())
        await self.op('reset')
        self.assertFalse(marker.exists())
        await self.missing()
        self.backend.spec.fixed = old  # restoring only servers.json must not restore the permit
        self.store.save()
        await self.restart()
        await self.missing()
        self.assertEqual((await self.current())['fixed']['phase'], 'paused')

    async def test_permission_roundtrip_does_not_silently_reenable_public_access(self):
        await self.create()
        await self.api('tools', allowed=['read_text', 'stat_path'])
        self.assertEqual((await self.current())['fixed']['phase'], 'changed')
        await self.api('tools', allowed=['read_text'])
        await self.restart()
        await self.missing()
        self.assertEqual((await self.current())['fixed']['phase'], 'paused')
        await self.op('settings', policy='auto')
        await self.restart()
        await self.missing()
        await self.op('resume')
        self.assertIn('text', await self.read())

    async def test_skill_selection_roundtrip_needs_local_resume(self):
        await self.create()
        async def library(action, **values):
            return await self.hub.library.update(dict(revision=self.hub.library.revision, action=action, **values))
        await library('import', text='---\nname: sample\ndescription: Test only\n---\nInternal instructions')
        await library('set', key='skill:sample', mode='on')
        await self.missing()
        await library('set', key='skill:sample', mode='off')
        await self.restart()
        await self.missing()
        await self.op('resume')
        self.assertIn('text', await self.read())

    async def test_manual_settings_cannot_rearm_behind_a_temporary_route(self):
        await self.create('manual')
        await self.restart()
        await self.api('start')
        await self.api('public', confirm=['read_text'])
        await self.api('workspace-link', confirm=['read_text'])
        for policy in ('auto', 'forward'):
            await self.op('settings', policy=policy, status=409)
        self.assertEqual((await self.current())['fixed']['policy'], 'manual')
        await self.restart()
        await self.missing()

    async def test_hot_restart_respects_first_approval_and_pause(self):
        await self.create('forward', approve=False)
        await self.api('restart')
        await self.missing()
        await self.op('resume')
        await self.list_at(self.url)
        await self.op('approve')
        await self.api('restart')
        self.assertEqual((await self.current())['fixed']['phase'], 'waiting')
        self.assertIn('error', await self.read())
        await self.op('approve')
        self.assertIn('text', await self.read())
        await self.api('stop')
        await self.api('start')
        await self.missing()
        self.assertEqual((await self.current())['fixed']['phase'], 'paused')

    async def test_no_automatic_reopen_behind_a_temporary_route(self):
        await self.create()
        self.hub.disconnect_all()  # synthetic loss of network, not a manual pause
        await self.api('public', confirm=['read_text'], status=409)
        await self.op('pause')
        await self.api('public', confirm=['read_text'])
        await self.api('workspace-link', confirm=['read_text'])
        await self.restart()
        await self.missing()
        self.assertFalse((await self.current())['public'])

    async def test_replacing_temporary_with_saved_requires_nonce_and_never_inherits_full(self):
        await self.create(tools=('read_text', 'request_status', 'request_shell'))
        await self.op('pause')
        await self.api('public', confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools()
        issued = await self.api('workspace-link', confirm=tools, continuous=True)
        temporary_url = self.edge + urlsplit(issued['value']).path
        await self.list_at(temporary_url)
        nonce = issued['nonce']
        ticket = await self.api('full-review', nonce=nonce, on_approve=True)
        await self.api('workspace-approve', nonce=nonce, confirm=tools,
                       full_confirm=ticket['confirm'], acknowledge=True)
        await self.op('resume', status=409)
        await self.op('resume', replace_nonce='old', status=409)
        await self.op('resume', replace_nonce=nonce, full_confirm=ticket['confirm'], acknowledge=True, status=409)
        self.assertTrue(self.backend.workspace.access.elevated(True, self.backend.grant.workspace_link))
        restored = await self.op('resume', replace_nonce=nonce)
        self.assertEqual(restored['nonce'], self.backend.fixed_link.nonce)
        self.assertIsNone(self.backend.workspace.access.session_id)
        await self.rpc('tools/list', url=temporary_url, status=404)
        self.assertIn('text', await self.read())

    async def test_fixed_full_approval_is_bound_to_review_and_save(self):
        from gateway.fixed import Saved
        await self.create(approve=False, tools=('read_text', 'request_status', 'request_shell'))
        link = self.backend.fixed_link
        access = self.backend.workspace.access

        async def review():
            ticket = await self.api('full-review', nonce=link.nonce, on_approve=True)
            return ticket['confirm']

        await self.op('approve', full_confirm='invalid', acknowledge=True, status=409)
        await self.op('approve', full_confirm=await review(), status=409)
        self.assertFalse(Saved.read(self.backend).approved)
        ticket = await review()
        with patch.object(self.store, 'save', side_effect=OSError('private')):
            await self.op('approve', full_confirm=ticket, acknowledge=True, status=400)
        self.assertFalse(link.active)
        self.assertIsNone(access.session_id)
        self.assertFalse(Saved.read(self.backend).approved)
        await self.op('approve', full_confirm=ticket, acknowledge=True, status=409)
        ticket = await review()
        await self.op('reset')
        self.path = urlsplit((await self.op('copy'))['value']).path
        await self.list_at(self.url)
        link = self.backend.fixed_link
        await self.op('approve', full_confirm=ticket, acknowledge=True, status=409)
        self.assertFalse(link.active)
        await self.op('approve', full_confirm=await review(), acknowledge=True)
        self.assertTrue(access.elevated(True, link))
        self.assertIsNone(access.key)
        self.assertTrue(Saved.read(self.backend).approved)
        await self.restart()
        self.assertTrue(self.backend.fixed_link.active)
        self.assertIsNone(self.backend.workspace.access.session_id)
        self.assertEqual((await self.read())['text'], 'hello\r\n')

    async def test_fixed_full_can_replace_only_the_reviewed_idle_temporary_connection(self):
        await self.api('tools', allowed=['read_text', 'edit_text', 'write_text', 'request_shell'])
        await self.api('public', confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools(hybrid=True)
        issued = await self.api('workspace-link', mode='hybrid', continuous=True, confirm=tools)
        self.path = urlsplit(issued['value']).path
        await self.list_at(self.url)
        nonce = issued['nonce']
        ticket = await self.api('full-review', nonce=nonce, on_approve=True)
        await self.api('workspace-approve', nonce=nonce, confirm=tools, mode='hybrid',
                       full_confirm=ticket['confirm'], acknowledge=True)
        await self.op('create', policy='auto', status=409)
        await self.op('create', policy='auto', replace_nonce='stale', status=409)
        await self.call_at(self.url, 'write_text', path='hello.txt', text='unsaved', expected_revision=0)
        await self.op('create', policy='auto', replace_nonce=nonce, status=409)
        self.assertEqual((await self.read())['text'], 'unsaved')
        await self.call_at(self.url, 'write_text', path='hello.txt', text='hello\r\n', expected_revision=1)
        with patch.object(self.store, 'save', side_effect=OSError('private')):
            await self.op('create', policy='auto', replace_nonce=nonce, status=400)
        self.assertTrue(self.backend.workspace.access.elevated(True, self.backend.grant.workspace_link))
        fixed = await self.op('create', policy='auto', replace_nonce=nonce)
        await self.missing()
        self.path = urlsplit(fixed['value']).path
        self.assertFalse(self.backend.fixed_link.active)
        self.assertIsNone(self.backend.workspace.access.session_id)
        self.assertIn('error', await self.read())
        await self.list_at(self.url)
        await self.op('approve')
        self.assertIsNone(self.backend.workspace.access.session_id)

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_full_fixed_setup_from_read_only_and_reuse(self):
        from playwright.async_api import async_playwright, expect
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 320, 'height': 720})
            page.set_default_timeout(7000)
            errors = []
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            await page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => { window.copied = text }}})")
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            full = page.locator('#ws-profiles .mode-button[data-mode=full]')
            confirm = page.locator('#confirm')
            card = page.locator('.dp-fixed-card')
            await full.click()
            await confirm.click()  # enable shell only
            await page.get_by_role('button', name='使用固定连接', exact=True).click()
            self.assertIsNone(self.backend.grant)
            await page.locator('#fixed-choice').select_option('forward')
            await confirm.click()
            await expect(page.locator('#modal-title')).to_have_text('固定地址已复制')
            value = await page.evaluate('window.copied')
            self.path = urlsplit(value).path
            self.assertNotIn(value, await page.content())
            await expect(page.locator('#link-approve')).to_be_hidden()
            self.assertIn('request_shell', [t['name'] for t in await self.list_at(self.url)])
            await page.get_by_role('button', name='继续设置完整访问', exact=True).click()
            await expect(page.locator('#grant-full')).to_be_checked()
            await expect(page.locator('#grant-warning')).to_be_visible()
            await expect(confirm).to_have_text('确认开启完整访问')
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth && dialog.scrollWidth <= dialog.clientWidth'))
            self.assertFalse(self.backend.fixed_link.active)
            await confirm.click()
            await expect(full).to_have_attribute('aria-pressed', 'true')
            self.assertIsNone(self.backend.workspace.access.key)
            result = await asyncio.wait_for(self.call_at(self.url, 'request_shell', command='Write-Output 681'), 10)
            self.assertEqual(result['output'].strip(), '681')
            await page.locator('#ws-profiles .mode-button[data-mode=ask]').click()
            await expect(full).to_be_enabled()
            await full.click()
            await page.locator('#full-start').click()
            await expect(full).to_have_attribute('aria-pressed', 'true')
            await card.get_by_role('button', name='暂停连接').click()
            await confirm.click()
            await expect(card).to_contain_text('已暂停')
            await full.click()
            await expect(page.locator('#modal-title')).to_have_text('恢复固定连接')
            await confirm.click()
            await expect(page.locator('#full-start')).to_be_visible()
            self.assertIsNone(self.backend.workspace.access.session_id)
            await page.locator('#full-start').click()
            await expect(full).to_have_attribute('aria-pressed', 'true')
            await self.api('restart')
            await expect(card).to_contain_text('等待本机批准')
            await card.get_by_role('button', name='允许本次访问').click()
            await expect(page.locator('#grant-full')).not_to_be_checked()
            await page.keyboard.press('Escape')
            await full.click()
            await expect(page.locator('#grant-full')).to_be_checked()
            await confirm.click()
            await expect(full).to_have_attribute('aria-pressed', 'true')
            self.assertEqual((await self.op('copy'))['value'], value)
            self.assertEqual((await self.call_at(self.url, 'request_shell', command='Write-Output 682'))['output'].strip(), '682')
            self.assertFalse(errors)
            await browser.close()

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_waiting_read_only_fixed_adds_shell_without_changing_address(self):
        from playwright.async_api import async_playwright, expect
        await self.create(approve=False)
        original = (await self.op('copy'))['value']
        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page()
            page.set_default_timeout(6000)
            await page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: null})")
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            full = page.locator('#ws-profiles .mode-button[data-mode=full]')
            confirm = page.locator('#confirm')
            await full.click()
            await expect(confirm).to_have_text('开启终端申请并继续')
            await confirm.click()
            await expect(confirm).to_have_text('恢复并继续')
            await confirm.click()
            await page.locator('#copy-waiting-fixed').click()
            await expect(page.locator('#fixed-address')).to_have_value(original)
            await expect(page.locator('#link-approve')).to_be_hidden()
            self.assertIn('request_shell', [t['name'] for t in await self.list_at(self.url)])
            await page.locator('#link-approve').click()
            await expect(page.locator('#grant-full')).to_be_checked()
            await expect(page.locator('#fixed-address')).to_have_count(0)
            await page.locator('#grant-full').uncheck()
            await expect(confirm).to_have_text('允许本次访问')
            await confirm.click()
            await expect(page.locator('.dp-fixed-tag')).to_have_text('已生效')
            self.assertIsNone(self.backend.workspace.access.session_id)
            self.assertEqual((await self.op('copy'))['value'], original)
            await full.click()
            await expect(page.locator('#full-start')).to_be_visible()
            await self.op('reset')
            await expect(page.locator('#dialog')).not_to_be_visible()
            self.assertFalse(self.backend.fixed_link.active)
            self.assertIsNone(self.backend.workspace.access.session_id)
            await self.missing()
            await browser.close()

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_temporary_full_to_fixed_requires_fresh_consent(self):
        from playwright.async_api import async_playwright, expect
        await self.api('tools', allowed=['read_text', 'request_shell'])
        await self.api('public', confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools()
        issued = await self.api('workspace-link', continuous=True, confirm=tools)
        self.path = urlsplit(issued['value']).path
        await self.list_at(self.url)
        ticket = await self.api('full-review', nonce=issued['nonce'], on_approve=True)
        await self.api('workspace-approve', nonce=issued['nonce'], confirm=tools,
                       full_confirm=ticket['confirm'], acknowledge=True)
        panel = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page()
            page.set_default_timeout(6000)
            await page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {}}})")
            await page.goto(self.panel + '/#' + panel)
            await self.expand_workspace(page)
            create = page.locator('.dp-fixed-card').get_by_role('button', name='创建固定连接')
            full = page.locator('#ws-profiles .mode-button[data-mode=full]')
            await expect(full).to_have_attribute('aria-pressed', 'true')
            await create.click()
            await expect(page.locator('#dialog')).to_contain_text('临时地址')
            await page.keyboard.press('Escape')
            await expect(page.locator('#dialog')).to_be_hidden()
            self.assertTrue(self.backend.workspace.access.elevated(True, self.backend.grant.workspace_link))
            await create.click()
            await page.locator('#confirm').click()
            await expect(page.locator('#modal-title')).to_have_text('固定地址已复制')
            await self.missing()
            self.assertIsNone(self.backend.workspace.access.session_id)
            self.path = urlsplit((await self.op('copy'))['value']).path
            await self.list_at(self.url)
            await page.locator('#link-approve').click()
            await expect(page.locator('#grant-full')).to_be_checked()
            self.assertFalse(self.backend.fixed_link.active)
            await page.locator('#confirm').click()
            await expect(full).to_have_attribute('aria-pressed', 'true')
            self.assertTrue(self.backend.workspace.access.elevated(True, self.backend.fixed_link))
            await browser.close()
