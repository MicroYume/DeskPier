"""Windows terminal and screen proposals, exercised over isolated loopback listeners."""

import asyncio
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from gateway.config import UserError
from gateway.tray import EMERGENCY, Tray
from gateway.workspace.terminal import OUTPUT_LIMIT, SHELL, SCREEN, run_shell, validate_command
if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
    from .test_workspace_image import make_png, url
else:
    from test_workspace_draft_mcp import WorkspaceRpc, temporary
    from test_workspace_image import make_png, url


@unittest.skipUnless(os.name == 'nt', 'Windows PowerShell')
class ProcessTests(unittest.TestCase):
    def test_actual_output_limits_unicode_environment_and_no_capture(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'DESKPIER_TEST_SECRET': 'PRIVATE'}):
            def execute(script, share=True):
                return run_shell(root, script, threading.Event(), share_output=share)
            result = execute('Write-Output "中文 <p>"\nWrite-Output $env:DESKPIER_TEST_SECRET\nexit 17')
            self.assertEqual(result['exit_code'], 17)
            self.assertEqual(result['output'].strip(), '中文 <p>')
            self.assertFalse(result['truncated'])
            self.assertEqual(execute('Write-Output "PRIVATE"', False), {'status': 'completed', 'exit_code': 0})
            result = execute("'a' * 200000")
            self.assertTrue(result['truncated'])
            self.assertEqual(result['output'], 'a' * OUTPUT_LIMIT)

    def test_reject_invisible_and_oversized_commands(self):
        for command in ['', '   ', 'x' * 8193, 'a\rb', 'a\x00b', 'a\u202eb', 'a\u200bb']:
            with self.subTest(command=command[:12]), self.assertRaises(UserError):
                validate_command(command)

    def test_timeout_and_pre_cancel(self):
        with tempfile.TemporaryDirectory() as root:
            cancel = threading.Event()
            script = 'Start-Sleep 30'
            self.assertEqual(run_shell(root, script, cancel, share_output=True, timeout=.25), {'status': 'timed_out'})
            cancel.set()
            self.assertEqual(run_shell(root, script, cancel, share_output=True), {'status': 'cancelled'})


@unittest.skipUnless(os.name == 'nt', 'Windows workspace')
class TerminalTests(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def full(self):
        review = await self.api('full-review')
        self.assertIsNone(review['expires'])
        self.assertEqual(review['target'], 'local')
        return (await self.api('full-start', acknowledge=True, confirm=review['confirm']))['value']

    async def local_call(self, token, tool=None, *, status=200, **args):
        response = await self.client.post(self.local + '/mcp/' + self.sid,
            headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'},
            json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call' if tool else 'tools/list',
                  'params': {'name': tool, 'arguments': args} if tool else {}})
        self.assertEqual(response.status_code, status)
        if status != 200:
            return None
        data = response.json()['result']
        if not tool:
            return [item['name'] for item in data['tools']]
        return {'error': True} if data.get('isError') else json.loads(data['content'][0]['text'])

    async def wait_job(self):
        job = self.backend.workspace.job
        if job:
            await asyncio.wait_for(asyncio.shield(job.task), 10)

    async def test_public_approves_exact_command_once_separately_from_output(self):
        _, endpoint, _ = await self.issue(mode='hybrid', tools=['read_text','write_text','edit_text', SHELL])
        local = self.backend.local_token
        listing = {t['name']: t for t in await self.list_at(endpoint)}
        self.assertTrue(listing[SHELL]['annotations']['destructiveHint'])
        self.assertNotIn(SCREEN, listing)
        for args in [{}, {'command':' '}, {'command': '1', 'automatic': True}, {'command':'2', 'cwd':'.'}]:
            self.assertIn('error', await self.call_at(endpoint, SHELL, **args))
        for share in [False, True]:
            command = 'Write-Output "SYNTHETIC_PRIVATE"; exit 3'
            info = await self.call_at(endpoint, SHELL, command=command)
            self.assertEqual(info['status'], 'pending')
            key = info['request_id']
            self.assertIsNone(self.backend.workspace.job)
            self.assertIn('error', await self.call_at(endpoint, SHELL, command='1'))
            self.assertNotIn('SYNTHETIC_PRIVATE', str(await self.api('state')))
            review = await self.api('review', request_id=key)
            self.assertEqual(review['diff'], command)
            await self.api('approve', request_id=key, confirm=review['confirm'], status=409)
            await self.api('approve-shell', request_id=key, confirm=review['confirm'], acknowledge=True,
                           share_output=share, command='2', status=409)
            confirm = (await self.api('review', request_id=key))['confirm']
            data = dict(request_id=key, confirm=confirm, share_output=share, acknowledge=True)
            await self.api('approve-shell', **data)
            await self.api('approve-shell', status=409, **data)
            await self.wait_job()
            self.assertNotIn('SYNTHETIC_PRIVATE', str(await self.api('state')))
            self.assertIn('error', await self.local_call(local, 'request_status', request_id=key))
            result = await self.call_at(endpoint, 'request_status', request_id=key)
            self.assertEqual(result['exit_code'], 3)
            self.assertEqual('output' in result, share)
            if share:
                self.assertEqual(result['output'].strip(), 'SYNTHETIC_PRIVATE')
                self.assertNotIn('output', await self.call_at(endpoint, 'request_status', request_id=key))
        self.assertFalse(self.backend.workspace.journal.entries)

    async def test_fresh_loopback_secret_isolated_from_public_and_normal_key(self):
        await self.api('full-review', status=409)
        _, endpoint, _ = await self.issue(mode='standard', tools=[SHELL, SCREEN, 'read_text'])
        ordinary = self.backend.local_token
        review = await self.api('full-review')
        await self.api('full-start', confirm=review['confirm'], acknowledge=False, status=409)
        await self.api('full-start', confirm=review['confirm'], acknowledge=True, status=409)
        token = await self.full()
        self.assertNotEqual(token, ordinary)
        self.assertNotIn(token, str(await self.api('state')) + self.store.path.read_text('utf8'))
        self.assertFalse(self.backend.check(True, token))
        self.assertEqual(await self.local_call(token), [SHELL, 'request_status'])
        self.assertIn('error', await self.local_call(token, SCREEN))
        outside = temporary(self) / 'fixture.txt'
        outside.write_bytes(b'OTHER')
        script = "Get-Content -LiteralPath '" + str(outside).replace("'", "''") + "'"
        request = await self.local_call(token, SHELL, command=script)
        self.assertEqual(request['status'], 'running')
        await self.wait_job()
        key = request['request_id']
        self.assertIn('error', await self.local_call(ordinary, 'request_status', request_id=key))
        self.assertIn('error', await self.call_at(endpoint,'request_status', request_id=key))
        self.assertEqual((await self.local_call(token, 'request_status', request_id=key))['output'].strip(), 'OTHER')
        request = await self.local_call(ordinary, SHELL, command='1')
        self.assertEqual(request['status'], 'pending')
        await self.api('reject', request_id=request['request_id'])
        self.assertEqual((await self.call_at(endpoint, SHELL, command='2'))['status'], 'pending')
        await self.api('full-stop')
        await self.local_call(token, status=401)
        self.assertTrue(await self.local_call(ordinary))
        self.assertNotIn(key, self.backend.workspace.results)

    async def test_unlimited_permissions_rotation_and_tray_emergency_stop(self):
        _, endpoint, _ = await self.issue(mode='standard', tools=[SHELL])
        token = await self.full()
        with patch('gateway.workspace.terminal.time.time', return_value=10**10):
            self.assertTrue(self.backend.workspace.access.accepts(token))
        await self.api('full-stop')
        await self.local_call(token, status=401)
        await self.api('state')
        token = await self.full()
        await self.api('rotate')
        await self.local_call(token, status=401)
        token = await self.full()
        await self.api('tools', allowed=[SHELL])
        self.assertTrue(await self.local_call(token))  # No change, including implicit request_status.
        await self.api('tools', allowed=[SHELL, 'read_text'])
        await self.local_call(token, status=401)
        token = await self.full()
        await self.local_call(token, SHELL, command='Start-Sleep 30')
        self.assertIn('error', await self.local_call(token, SHELL, command='1'))
        self.assertTrue(self.backend.workspace.job)
        Tray(self.hub).dispatch(EMERGENCY)
        await self.wait_job()
        await self.local_call(token, status=401)
        self.assertFalse(self.backend.workspace.results)
        self.assertIsNone(self.backend.workspace.job)
        await self.rpc('tools/list', url=endpoint, status=404)

    async def test_revoke_public_command_cancels_running_process(self):
        issued, endpoint, _ = await self.issue(mode='standard', tools=[SHELL])
        import win32api
        import win32con
        import win32event

        script = (
            "$child = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') "
            "-WindowStyle Hidden -ArgumentList '-NoProfile -NonInteractive -Command Start-Sleep 30' -PassThru\n"
            "Set-Content -LiteralPath started.tmp -Encoding Ascii -Value $child.Id\n"
            "Rename-Item -LiteralPath started.tmp -NewName started.txt\nStart-Sleep 30"
        )
        key = (await self.call_at(endpoint, SHELL, command=script))['request_id']
        confirm = (await self.api('review', request_id=key))['confirm']
        await self.api('approve-shell', request_id=key, confirm=confirm, acknowledge=True, share_output=True)
        async with asyncio.timeout(10):
            while not (self.root / 'started.txt').is_file():
                await asyncio.sleep(.05)
        child = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int((self.root / 'started.txt').read_text('ascii')))
        try:
            self.assertEqual(win32event.WaitForSingleObject(child, 0), win32event.WAIT_TIMEOUT)
            await self.api('workspace-revoke', nonce=issued['nonce'])
            await self.wait_job()
            self.assertEqual(win32event.WaitForSingleObject(child, 1000), win32event.WAIT_OBJECT_0)
        finally:
            child.Close()
        self.assertIsNone(self.backend.workspace.job)
        self.assertNotIn(key, self.backend.workspace.results)

    async def test_screenshot_no_path_one_frame_no_sharing_after_revoke(self):
        issued, endpoint, _ = await self.issue(mode='standard', tools=[SCREEN])
        self.assertIn('error', await self.call_at(endpoint, SCREEN, path='hello.txt'))
        self.assertIn('error', await self.call_at(endpoint, 'request_image'))
        key = (await self.call_at(endpoint, SCREEN))['request_id']
        confirm = (await self.api('review', request_id=key))['confirm']
        await self.api('approve', request_id=key, confirm=confirm, status=409)
        await self.api('approve-image', request_id=key, confirm=confirm, image=url(make_png(2, 3)))
        await self.api('workspace-revoke', nonce=issued['nonce'])
        self.assertIsNone(self.backend.workspace.shared_image)
        self.assertNotIn(key, self.backend.workspace.results)

    async def test_discard_pending_output_timer_and_last_state_together(self):
        await self.api('tools', allowed=[SHELL])
        ws = self.backend.workspace
        fake = {'status': 'completed', 'exit_code': 0, 'output': 'PRIVATE', 'truncated': False}
        with patch('gateway.workspace.terminal.run_shell', return_value=fake):
            for action in ('read', 'expire', 'full-stop', 'rotate', 'evict', 'emergency'):
                with self.subTest(action=action):
                    token = await self.full()
                    key = (await self.local_call(token, SHELL, command='1'))['request_id']
                    await self.wait_job()
                    item = ws.results[key]
                    timer = item['output_timer']
                    self.assertIn('output', item['result'])
                    self.assertEqual(ws.info()['shell_job']['id'], key)
                    if action in ('read', 'expire'):
                        if action == 'expire':
                            item['output_until'] = 0
                        response = await self.local_call(token, 'request_status', request_id=key)
                        self.assertEqual('output' in response, action == 'read')
                    elif action == 'evict':
                        dummy = {'change': {'op': 'write_text'}, 'public': False, 'token': self.backend.local_token}
                        for i in range(64):
                            ws.store_result(str(i), dummy, 'rejected')
                    elif action == 'emergency':
                        self.hub.emergency_stop()
                    else:
                        await self.api(action)
                    self.assertTrue(timer.cancelled())
                    self.assertNotIn('output', item['result'])
                    self.assertNotIn('output_timer', item)
                    if action not in ('read', 'expire'):
                        self.assertNotIn(key, ws.results)
                        self.assertIsNone(ws.info()['shell_job'])
                    await self.api('full-stop')

    async def test_admin_disk_write_and_automatic_command_exclude_one_another(self):
        await self.api('tools', allowed=[SHELL, 'write_text'])
        ws = self.backend.workspace
        token = await self.full()
        key = (await self.local_call(self.backend.local_token, 'write_text', path='demo.txt', text='sample'))['request_id']
        ticket = (await self.api('review', request_id=key))['confirm']
        entered, release = threading.Event(), threading.Event()
        commit = ws.journal.commit

        def delayed(*args):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('test timed out')
            return commit(*args)

        with patch.object(ws.journal, 'commit', delayed):
            task = asyncio.create_task(self.api('approve', request_id=key, confirm=ticket))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                self.assertIn('error', await self.local_call(token, SHELL, command='1'))
                self.assertIsNone(ws.job)
            finally:
                release.set()
                await task
        self.assertEqual((self.root / 'demo.txt').read_bytes(), b'sample')
        history_id = ws.journal.entries[0]['id']
        ticket = (await self.api('history-preview', request_id=history_id))['confirm']
        running = await self.local_call(token, SHELL, command='Start-Sleep 30')
        await self.api('undo', request_id=history_id, confirm=ticket, status=409)
        await self.api('cancel-test-job', request_id=running['request_id'], status=409)
        self.assertEqual(await self.api('cancel-shell', request_id=running['request_id']), {'status': 'cancelled'})
        self.assertTrue((self.root / 'demo.txt').exists())

    async def test_old_panel_cannot_close_another_full_session(self):
        await self.api('tools', allowed=[SHELL])
        old = await self.full()
        old_id = self.backend.workspace.info()['full_access_id']
        await self.api('full-stop', session_id=old_id)
        new = await self.full()
        await self.api('full-stop', session_id=old_id, status=409)
        await self.local_call(old, status=401)
        self.assertEqual(await self.local_call(new), [SHELL, 'request_status'])

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_single_frame_command_and_local_access(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 360, 'height': 780})
            page.set_default_timeout(12000)
            errors = []
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            await page.add_init_script('''
                Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => {
                  window.copiedLength = text.length;
                }}});
                Object.defineProperty(navigator.mediaDevices, 'getDisplayMedia', {value: async opts => {
                  if (opts.audio !== false) throw Error('audio not disabled');
                  const canvas = document.createElement('canvas');
                  canvas.width = 300; canvas.height = 120;
                  const ctx = canvas.getContext('2d');
                  const stream = canvas.captureStream(10);
                  window.syntheticTrack = stream.getVideoTracks()[0];
                  ctx.fillStyle = 'green'; ctx.fillRect(0, 0, 300, 120);
                  return stream;
                }});
            ''')
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            await page.locator('#agent-tools summary').click()
            for count, name in enumerate(['启用 截取一帧', '启用 运行终端命令'], 1):
                switch = page.get_by_role('button', name=name)
                await expect(switch).to_have_attribute('aria-pressed', 'false')
                await switch.click()
                await page.locator('#confirm').click()
                await expect(page.locator('#agent-tools summary')).to_contain_text(f'{count} / 9')
            _, endpoint, _ = await self.issue(mode='standard', tools=self.backend.allowed())
            key = (await self.call_at(endpoint, SCREEN))['request_id']
            await page.get_by_role('button', name='选择截屏来源').click()
            send = page.locator('#approve')
            await expect(send).to_be_disabled()
            await page.locator('#capture-frame').click()
            await expect(send).to_be_enabled(timeout=8000)
            await expect(page.locator('#image-preview')).to_be_visible()
            self.assertEqual(await page.evaluate('window.syntheticTrack.readyState'), 'ended')
            self.assertEqual((await self.call_at(endpoint, 'request_status', request_id=key))['status'], 'pending')
            async with page.expect_response('**/api/approve-image') as approved:
                await send.click()
            self.assertTrue((await approved.value).ok)
            result = await self.rpc('tools/call', {'name': 'request_status', 'arguments': {'request_id': key}}, url=endpoint)
            self.assertEqual(result['content'][1]['type'], 'image')
            self.assertEqual((await self.call_at(endpoint, 'request_status', request_id=key))['status'], 'consumed')
            script = 'Write-Output "<b>样本</b>"\nexit 7'
            key = (await self.call_at(endpoint, SHELL, command=script))['request_id']
            await page.get_by_role('button', name='核对命令').click()
            await expect(page.locator('#approve-output')).to_have_text('运行并分享输出')
            self.assertEqual(await page.locator('#file-diff').text_content(), script)
            await expect(page.locator('#file-diff b')).to_have_count(0)
            await expect(send).to_be_enabled()
            async with page.expect_response('**/api/approve-shell') as approved:
                await send.click()
            self.assertTrue((await approved.value).ok)
            await self.wait_job()
            self.assertEqual(await self.call_at(endpoint, 'request_status', request_id=key),
                             {'status': 'completed', 'exit_code': 7})
            await expect(page.locator('#shell-status')).to_contain_text('退出码 7')
            await page.locator('.mode-button[data-mode=full]').click()
            await expect(page.locator('#dialog')).to_contain_text('当前地址不支持连续调用')
            await page.keyboard.press('Escape')
            self.assertTrue(self.backend.grant.workspace_link.active)
            self.assertIsNone(self.backend.workspace.access.key)
            await page.locator('#local-tools > summary').click()
            await page.locator('[data-op=credentials]').click()
            await page.locator('[data-op=local-review]').click()
            start = page.locator('#full-start')
            await expect(page.locator('#full-ack')).to_have_count(0)
            await expect(page.locator('.access-risks strong')).to_have_count(3)
            await expect(start).to_be_enabled()
            await start.click()
            await expect(page.locator('#copy-access')).to_be_enabled()
            await expect(page.locator('#access-alert')).to_be_visible()
            token = self.backend.workspace.access.key
            self.assertNotIn(token, await page.content())
            self.assertNotIn(token, await page.evaluate('JSON.stringify(sessionStorage) + JSON.stringify(localStorage)'))
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth && dialog.scrollWidth <= dialog.clientWidth'))
            await page.locator('#copy-access').click()
            await expect(page.locator('#dialog')).not_to_be_visible()
            self.assertEqual(await page.evaluate('window.copiedLength'), len(token))
            await page.locator('[data-op=emergency-stop]').click()
            await expect(page.locator('#access-alert')).to_be_hidden()
            await self.local_call(token, status=401)
            await self.rpc('tools/list', url=endpoint, status=404)
            self.assertFalse(errors)
            await browser.close()

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_external_revoke_closes_frame_and_credential(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api('ticket'))['value']
        issued, endpoint, _ = await self.issue(mode='standard', tools=[SCREEN, SHELL])
        await self.call_at(endpoint, SCREEN)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page()
            page.set_default_timeout(10000)
            await page.add_init_script('''
                Object.defineProperty(navigator.mediaDevices, 'getDisplayMedia', {value: async () => {
                    window.waiting = true;
                    return new Promise(resolve => { window.late = () => {
                        const stream = document.createElement('canvas').captureStream();
                        window.syntheticTrack = stream.getVideoTracks()[0];
                        resolve(stream);
                    }; });
                }});
            ''')
            await page.goto(self.panel + '/#' + ticket)
            await page.get_by_role('button', name='选择截屏来源').click()
            await page.locator('#capture-frame').click()
            self.assertTrue(await page.evaluate('window.waiting'))
            await self.api('workspace-revoke', nonce=issued['nonce'])
            await expect(page.locator('#dialog')).to_be_hidden(timeout=8000)
            await page.evaluate('window.late()')
            await page.wait_for_function("window.syntheticTrack.readyState === 'ended'")
            self.assertIsNone(self.backend.workspace.shared_image)
            await page.locator('.mode-button[data-mode=full]').click()
            await expect(page.locator('#modal-title')).to_have_text('生成 Gemini 连接地址？')
            await page.keyboard.press('Escape')
            self.assertIsNone(self.backend.grant.workspace_link)
            self.assertIsNone(self.backend.workspace.access.key)
            await page.locator('#local-tools > summary').click()
            await page.locator('[data-op=credentials]').click()
            await page.locator('[data-op=local-review]').click()
            await page.locator('#full-start').click()
            await expect(page.locator('#copy-access')).to_be_enabled()
            await self.api('full-stop')
            await expect(page.locator('#dialog')).to_be_hidden(timeout=8000)
            await expect(page.locator('#access-alert')).to_be_hidden()
            self.assertIsNone(self.backend.workspace.access.key)
            await browser.close()
