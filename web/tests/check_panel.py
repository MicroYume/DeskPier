"""Standalone development checks. Run from the project root after building web/."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import test_gateway
import test_workspace
from playwright.async_api import async_playwright, expect


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    api = test_gateway.GatewayTests.api
    rpc = test_gateway.GatewayTests.rpc

    async def asyncSetUp(self):
        pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        self.browser = await pw.chromium.launch(channel='msedge', headless=True)
        self.addAsyncCleanup(self.browser.close)

    async def gateway(self, *, classic=False):
        with patch.dict(os.environ):
            # Match a normal double-click. No dev opt-in flag or simulated button click.
            os.environ.pop('DESKPIER_OVERVIEW', None)
            if classic:
                os.environ['DESKPIER_OVERVIEW'] = '0'
            await test_gateway.GatewayTests.setup_gateway(self)
        self.addAsyncCleanup(test_gateway.GatewayTests.asyncTearDown, self)

    async def enter(self):
        page = await self.browser.new_page()
        page.set_default_timeout(6500)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        self.addCleanup(self.assertEqual, errors, [])
        ticket = (await self.api('ticket'))['value']
        await page.goto(self.panel + '/#' + ticket)
        root = page.locator('#overview-pane')
        await expect(root.get_by_role('heading', name='连接总览')).to_be_visible()
        await expect(page.locator('#workspace')).to_be_hidden()
        return page, root

    async def test_home_on_open_and_refresh_without_classic_flash(self):
        await self.gateway()
        page = await self.browser.new_page()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_bundle(route):
            started.set()
            await asyncio.wait_for(release.wait(), 6)
            await route.continue_()

        await page.route('**/overview.js', slow_bundle, times=1)
        ticket = (await self.api('ticket'))['value']
        await page.goto(self.panel + '/#' + ticket, wait_until='domcontentloaded')
        root = page.locator('#overview-pane')
        home = root.get_by_role('heading', name='连接总览')
        try:
            await asyncio.wait_for(started.wait(), 5)
            self.assertTrue(await page.locator('#workspace').is_hidden())
        finally:
            release.set()
        await expect(home).to_be_visible()
        await expect(root.get_by_role('button', name='返回控制台')).to_have_count(0)
        await expect(page.locator('#workspace')).to_have_count(0)
        await page.wait_for_event('response', predicate=lambda r: r.url.endswith('/api/state'), timeout=5000)
        await expect(home).to_be_visible()
        await page.reload()
        await expect(home).to_be_visible()
        await expect(page.locator('#workspace')).to_be_hidden()
        await expect(page.locator('#locked')).to_be_hidden()

    async def test_home_bundle_failure_keeps_session_and_can_retry(self):
        await self.gateway()
        page = await self.browser.new_page()
        await page.route('**/overview.js', lambda route: route.abort(), times=1)
        ticket = (await self.api('ticket'))['value']
        await page.goto(self.panel + '/#' + ticket)
        await expect(page.locator('#toast')).to_contain_text('连接总览加载失败')
        await expect(page.locator('#locked')).to_be_hidden()
        await page.locator('#overview-open').click(timeout=3000)
        await expect(page.locator('#overview-pane h1')).to_have_text('连接总览')
        await expect(page.locator('#workspace')).to_be_hidden()

    async def test_inline_management_targets_only_the_open_service(self):
        await self.gateway()
        await self.api('start')
        page, root = await self.enter()
        await root.get_by_role('button', name='MCP 服务').click()
        await root.get_by_role('searchbox').fill('second')
        await expect(root.locator('article')).to_have_count(1)
        row = root.locator('article').filter(has_text='second')
        await row.locator('button.row').click()
        await row.get_by_role('button', name='启动服务').click()
        await expect(row.locator('.status')).to_have_text('运行中')
        await row.get_by_role('button', name='测试连接').click()
        await expect(page.locator('#modal-title')).to_have_text('本机连接正常')
        await page.keyboard.press('Escape')
        await row.get_by_role('button', name='开启公网访问').click()
        await expect(page.locator('#dialog')).to_contain_text('get_todos')
        await page.keyboard.press('Escape')
        self.assertFalse(self.hub.backends['second'].grant)
        await self.api('public', 'second', confirm=['get_courses', 'get_todos'])
        await expect(row.locator('.remote')).to_contain_text('待接入')
        await row.get_by_role('button', name='停止', exact=True).click()
        await expect(page.locator('#dialog')).to_contain_text('撤销公网授权')
        self.assertTrue(self.hub.backends['second'].grant)
        await page.locator('#confirm').click()
        await expect(row.locator('.status')).to_have_text('已停止')
        self.assertFalse(self.hub.backends['second'].grant)
        self.assertEqual(self.hub.backends['demo'].state, 'running')
        await expect(root).to_be_visible()

    async def test_permissions_editor_keyboard_filter_and_bulk_are_bound_to_one_service(self):
        await self.gateway()
        await self.api('start', 'second')
        await self.api('public', 'second', confirm=['get_courses', 'get_todos'])
        page, root = await self.enter()
        requests = []
        page.on('request', lambda r: requests.append(r.post_data_json) if r.url.endswith('/api/tools') else None)
        row = root.locator('article').filter(has_text='second')
        await row.locator('button.row').click()
        await row.get_by_role('button', name='工具权限', exact=True).click()
        editor = row.locator('.permission-editor')
        await expect(editor.get_by_role('note')).to_contain_text('撤销公网授权')
        on = editor.get_by_role('switch', name='关闭工具 get_courses')
        off = editor.get_by_role('switch', name='启用工具 echo')
        await expect(on).to_be_checked()
        await expect(off).not_to_be_checked()
        # Tailwind's @property initial values may be absent in shadow roots.
        position = '(s) => s.firstElementChild.getBoundingClientRect().x - s.getBoundingClientRect().x'
        self.assertGreater(await on.evaluate(position), await off.evaluate(position) + 10)
        await off.press('Space')
        dialog = editor.get_by_role('dialog')
        await expect(dialog).to_contain_text('echo')
        await dialog.get_by_role('button', name='取消').click()
        await expect(off).not_to_be_checked()
        self.assertFalse(requests)
        field = editor.get_by_role('searchbox')
        await field.fill('GET_COURSES')
        await expect(editor.get_by_role('switch')).to_have_count(1)
        await editor.get_by_role('button', name='全部启用').click()
        await expect(dialog).to_contain_text('echo')
        await expect(dialog).to_contain_text('撤销当前公网授权')
        await dialog.get_by_role('button', name='确认修改').click()
        await expect(editor.get_by_role('button', name='全部启用')).to_be_disabled()
        await expect(editor.get_by_role('note')).to_have_count(0)
        await editor.get_by_role('button', name='全部关闭').click()
        await expect(editor.get_by_role('button', name='全部关闭')).to_be_disabled()
        await field.press('Escape')
        await expect(editor.get_by_role('switch')).to_have_count(3)
        self.assertEqual([(q['id'], q['allowed']) for q in requests],
                         [('second', ['get_courses', 'get_todos', 'echo']), ('second', [])])
        self.assertNotEqual(requests[0]['tools_revision'], requests[1]['tools_revision'])
        self.assertFalse(self.hub.backends['second'].grant)
        self.assertEqual(self.hub.backends['demo'].spec.allowed_tools, ['get_courses', 'get_todos'])
        await expect(page.locator('#workspace')).to_be_hidden()

    async def test_permissions_editor_invalidates_stale_confirmation_and_locks_in_flight(self):
        await self.gateway()
        await self.api('start')
        page, root = await self.enter()
        row = root.locator('article').filter(has_text='demo')
        await row.locator('button.row').click()
        await row.get_by_role('button', name='工具权限', exact=True).click()
        editor = row.locator('.permission-editor')
        await editor.get_by_role('button', name='全部启用').click()
        await expect(editor.get_by_role('dialog')).to_be_visible()
        await self.api('tools', allowed=['get_todos'])
        await expect(editor.get_by_role('dialog')).to_be_hidden()
        await expect(editor.get_by_role('status')).to_contain_text('重新核对')
        pending, release = asyncio.Event(), asyncio.Event()
        writes = []

        async def pause(route):
            writes.append(route.request.post_data_json['allowed'])
            pending.set()
            await asyncio.wait_for(release.wait(), 7)
            await route.continue_()

        await page.route('**/api/tools', pause)
        await editor.get_by_role('switch', name='启用工具 echo').press('Enter')
        await editor.get_by_role('button', name='确认修改').click()
        try:
            await asyncio.wait_for(pending.wait(), 4)
            await expect(editor.get_by_role('switch').first).to_be_disabled()
            await expect(editor.get_by_role('button', name='全部关闭')).to_be_disabled()
            await editor.get_by_role('button', name='全部关闭').evaluate('(el) => el.click()')
            await self.api('tools', allowed=['get_courses'])
        finally:
            release.set()
        await expect(page.locator('#toast')).to_contain_text('重新核对')
        await expect(editor.get_by_role('switch', name='关闭工具 get_courses')).to_be_enabled()
        self.assertEqual(writes, [['get_todos', 'echo']])
        self.assertEqual(self.hub.backends['demo'].allowed(), ['get_courses'])

    async def test_permissions_editor_preview_narrow_empty_and_offline(self):
        page = await self.browser.new_page(viewport={'width': 320, 'height': 844})
        page.set_default_timeout(4000)
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        await page.goto((ROOT / 'web/preview.html').as_uri())
        await page.get_by_role('button', name='MCP 服务').click()
        row = page.locator('article').filter(has_text='设计素材库')
        await row.locator('button.row').click()
        await row.get_by_role('button', name='工具权限', exact=True).click()
        editor = row.locator('.permission-editor')
        await expect(editor.get_by_role('switch')).to_be_disabled()
        await expect(editor.get_by_role('button', name='全部关闭')).to_be_disabled()
        await page.evaluate("server('design').tools = []; demo.update(state)")
        await expect(editor.get_by_text('服务未运行', exact=True)).to_be_visible()
        await page.evaluate("server('design').state = 'running'; demo.update(state)")
        await expect(editor.get_by_text('暂无可用工具')).to_be_visible()
        await page.evaluate("server('design').tools = [{name:'long_'.repeat(30)}]; demo.update(state)")
        await expect(editor.get_by_role('switch')).to_be_enabled()
        self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), 320)
        self.assertTrue(await editor.locator('li').evaluate('(e) => e.scrollWidth <= e.clientWidth'))
        await editor.get_by_role('searchbox').fill('missing')
        await expect(editor.get_by_text('没有匹配的工具')).to_be_visible()
        await editor.get_by_role('button', name='全部启用').click()
        await expect(editor.get_by_role('dialog')).to_be_visible()
        await page.keyboard.press('Escape')
        await editor.get_by_role('searchbox').press('Escape')
        await expect(editor.get_by_role('switch')).not_to_be_checked()
        self.assertEqual(errors, [])

    async def test_tool_call_temporary_link_and_local_history_are_separate(self):
        await self.gateway()
        sid = 'superstar_checker'
        await asyncio.gather(self.api('start', sid), self.api('start'))
        await self.api('public', sid, confirm=['get_courses'])
        issued = await self.api('course-link', sid, confirm=['get_courses'])
        url = self.edge + '/session/' + issued['value'].rsplit('/', 1)[1]

        async def remote(method, **params):
            reply = await self.client.post(url, headers={**self.host, 'Accept': 'application/json, text/event-stream'},
                json={'jsonrpc': '2.0', 'id': 5, 'method': method, 'params': params})
            self.assertEqual(reply.status_code, 200)
            return reply.json()['result']

        await remote('tools/list')
        self.assertTrue((await remote('tools/call', name='get_courses'))['isError'])
        self.assertEqual((await self.api('call-list', sid))['rows'], [])
        await self.api('course-approve', sid, nonce=issued['nonce'])
        page, root = await self.enter()
        reads = []
        page.on('request', lambda req: reads.append(req.post_data_json['id'])
                if req.url.endswith('/api/call-list') else None)
        await root.get_by_role('button', name='MCP 服务').click()
        self.assertTrue((await remote('tools/call', name='get_courses'))['structuredContent']['demo'])
        await self.rpc('tools/call', {'name': 'get_todos', 'arguments': {'cursor': 'PRIVATE_CURSOR'}})
        row = root.locator('article').filter(has_text=sid)
        await expect(root.locator('.call-toggle')).to_have_count(2, timeout=7000)
        self.assertEqual(reads, [])
        await row.locator('.call-toggle').click()
        await row.locator('.dp-call-row').click()
        self.assertEqual(reads, [sid])
        await expect(row.locator('.dp-call-row')).to_contain_text('get_courses')
        detail = row.locator('.dp-call-detail')
        for text in ('临时连接', '无参数', '含结构化数据'):
            await expect(detail).to_contain_text(text)
        await expect(detail).not_to_contain_text('天文观测入门')
        await row.locator('.call-toggle').click()
        await expect(detail).to_have_count(0)
        await root.get_by_role('button', name='操作记录').click()
        section = root.locator('.histories .call-history').filter(has_text=sid)
        await section.locator('.call-toggle').click()
        await section.get_by_role('button', name='清空记录').click()
        await section.get_by_role('button', name='取消').click()
        await section.get_by_role('button', name='清空记录').click()
        await section.get_by_role('button', name='确认清空').click()
        await expect(section).to_have_count(0)
        self.assertEqual((await self.api('call-list', sid))['rows'], [])
        await expect(root.locator('.histories .call-toggle')).to_contain_text('demo')
        await root.get_by_role('button', name='MCP 服务').click()
        demo = root.locator('article').filter(has_text='demo')
        await demo.locator('.call-toggle').click()
        await demo.locator('.dp-call-row').click()
        await expect(demo.locator('.dp-call-status')).to_have_text('工具报错')
        await expect(demo.locator('.dp-call-chip')).to_have_text('cursor')
        await expect(root).not_to_contain_text('PRIVATE_CURSOR')
        await demo.locator('button.row').click()
        history = demo.locator('.call-history')
        for text in ('get_todos', '工具报错', '本机客户端', 'cursor'):
            await expect(history).to_contain_text(text)
        await expect(history).not_to_contain_text('PRIVATE_CURSOR')
        await history.get_by_role('button', name='清空记录').click()
        await history.get_by_role('button', name='确认清空').click()
        await expect(history).to_have_count(0)
        self.assertEqual((await self.api('call-list'))['rows'], [])

    async def test_tool_call_running_to_finished_and_late_response_after_collapse(self):
        await self.gateway()
        await self.api('start')
        page, root = await self.enter()
        service = root.locator('article').filter(has_text='demo')
        session = self.hub.backends['demo'].session
        original = session.call_tool
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await asyncio.wait_for(release.wait(), 15)
            return await original(*args, **kwargs)

        toggle = service.locator('.call-toggle')
        with patch.object(session, 'call_tool', side_effect=delayed):
            task = asyncio.create_task(self.rpc('tools/call', {'name': 'get_courses'}))
            try:
                await asyncio.wait_for(started.wait(), 4)
                await expect(toggle).to_contain_text('运行中', timeout=7000)
                await toggle.click()
                await service.locator('.dp-call-row').press('Enter')
                await expect(service.locator('.dp-call-detail')).to_contain_text('等待返回')
            finally:
                release.set()
                await task
        await expect(service.locator('.dp-call-status')).to_have_text('已完成', timeout=7000)
        await expect(service.locator('.dp-call-detail')).to_contain_text('含结构化数据')
        await toggle.click()
        blocked, resume = asyncio.Event(), asyncio.Event()

        async def slow_list(route):
            response = await route.fetch()
            blocked.set()
            await asyncio.wait_for(resume.wait(), 6)
            await route.fulfill(response=response)

        await page.route('**/api/call-list', slow_list, times=1)
        async with page.expect_response('**/api/call-list'):
            try:
                await toggle.click()
                await asyncio.wait_for(blocked.wait(), 4)
                await toggle.click()
            finally:
                resume.set()
        await expect(root.locator('.dp-call-row')).to_have_count(0)
        await toggle.click()
        await expect(service.locator('.dp-call-row')).to_be_visible()
        await self.api('stop')
        await expect(toggle).to_have_count(0, timeout=7000)
        await expect(root.locator('.dp-call-row')).to_have_count(0)

    async def test_tool_call_stale_response_and_expired_panel_session(self):
        await self.gateway()
        await self.api('start')
        await self.rpc('tools/call', {'name': 'get_courses'})
        old = await self.api('call-list')
        await self.api('call-clear', revision=old['revision'])
        await self.rpc('tools/call', {'name': 'get_todos'})
        page, root = await self.enter()
        toggle = root.locator('.call-toggle')
        await page.route('**/api/call-list', lambda route: route.fulfill(json=old), times=1)
        await toggle.click()
        await expect(root.locator('.call-body')).to_contain_text('记录已更新')
        await expect(root.locator('.dp-call-row')).to_have_count(0)
        await expect(root.get_by_role('button', name='清空记录')).to_have_count(0)
        await self.rpc('tools/call', {'name': 'get_todos'})
        await expect(root.locator('.dp-call-row')).to_have_count(2, timeout=7000)
        await expect(root.locator('.call-body')).not_to_contain_text('get_courses')
        await root.locator('.dp-call-row').first.click()
        await expect(root.locator('.dp-call-detail')).to_be_visible()
        await page.route('**/api/call-list', lambda route: route.fulfill(status=401), times=1)
        await self.rpc('tools/call', {'name': 'get_todos'})
        await expect(page.locator('#locked')).to_be_visible(timeout=7000)
        await expect(page.locator('.dp-call-row, .dp-call-detail, .call-item')).to_have_count(0)

    async def test_tool_call_preview_narrow_escaping_and_keyboard(self):
        page = await self.browser.new_page(viewport={'width': 320, 'height': 844})
        page.set_default_timeout(4000)
        await page.goto((ROOT / 'web/preview.html').as_uri())
        await page.get_by_role('button', name='MCP 服务').click()
        await page.evaluate("""() => {
            const s = server('xuexitong')
            Object.assign(s.calls[0], {name: '<img src=x>' + 'a'.repeat(120),
                argument_names: ['<img src=x>' + 'b'.repeat(65)], argument_count: 3})
            s.call_revision++
            demo.update(state)
        }""")
        await page.locator('.call-toggle').press('Space')
        row = page.locator('.dp-call-row').first
        await row.press('Enter')
        await expect(row).to_contain_text('<img src=x>')
        await expect(page.locator('.dp-call-detail')).to_contain_text('另有 2 项未显示')
        await expect(page.locator('.call-body img')).to_have_count(0)
        self.assertTrue(await page.locator('.dp-call-list').evaluate('(el) => el.scrollWidth <= el.clientWidth'))
        self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), 320)
        await row.press('Escape')
        await expect(row).to_be_focused()
        await expect(page.locator('.dp-call-detail')).to_have_count(0)

    async def test_busy_probe_only_runs_once_and_does_not_switch_target(self):
        await self.gateway()
        await self.api('start', 'second')
        page, root = await self.enter()
        row = root.locator('article').filter(has_text='second')
        await row.locator('button.row').click()
        requests = []
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def delayed_probe(route):
            requests.append(route.request.post_data_json['id'])
            blocked.set()
            await asyncio.wait_for(release.wait(), 6)
            await route.continue_()

        await page.route('**/api/probe', delayed_probe)
        probe = row.get_by_role('button', name='测试连接')
        try:
            await probe.evaluate('(button) => { button.click(); button.click() }')
            await asyncio.wait_for(blocked.wait(), 4)
            await expect(probe).to_be_disabled()
            await expect(root.get_by_role('button', name='添加服务')).to_be_disabled()
            await expect(root.get_by_role('button', name='退出网关')).to_be_disabled()
        finally:
            release.set()
        await expect(page.locator('#modal-title')).to_have_text('本机连接正常')
        await page.keyboard.press('Escape')
        await expect(probe).to_be_enabled()
        self.assertEqual(requests, ['second'])

    async def test_import_and_add_use_existing_dialogs(self):
        await self.gateway()
        page, root = await self.enter()
        add = root.get_by_role('button', name='添加服务')
        await add.click()
        await page.keyboard.press('Escape')
        await expect(add).to_have_attribute('aria-expanded', 'false')
        await add.click()
        await root.get_by_role('heading', name='连接总览').click()
        await expect(add).to_have_attribute('aria-expanded', 'false')
        for label, field in [('添加本地目录', '#folder-path'), ('粘贴 JSON', '#json-text'), ('从 Codex 导入', '#content .import-row')]:
            await root.get_by_role('button', name='添加服务').click()
            await root.get_by_text(label, exact=True).click()
            await expect(page.locator(field).first).to_be_visible()
            await page.keyboard.press('Escape')
            await expect(root).to_be_visible()
        await expect(root.locator('article')).to_have_count(3)

    async def folder(self):
        # The gateway rejects folders within its own installation tree.
        tmp = tempfile.TemporaryDirectory(dir=ROOT.parent, prefix='gateway-ws-')
        self.addCleanup(tmp.cleanup)
        await self.gateway()
        sid = (await self.api('add-folder', path=tmp.name, title='文稿'))['id']
        names = ['read_text', 'request_status', 'write_text', 'edit_text']
        await self.api('tools', sid, allowed=names)
        return sid, names, Path(tmp.name)

    async def test_home_workspace_mode_and_tool_controls(self):
        sid, names, folder = await self.folder()
        page, root = await self.enter()
        row = root.locator('article').filter(has_text='文稿')
        await row.locator('button.row').click()
        await expect(row.locator('.workspace-detail')).to_be_visible()
        await expect(row).not_to_contain_text(str(folder))
        for mode, label in [('auto', '自动审核'), ('ask', '要求审核')]:
            button = row.get_by_role('button', name=label)
            await button.click()
            await expect(button).to_have_attribute('aria-pressed', 'true', timeout=3000)
            self.assertEqual(self.hub.backends[sid].info()['workspace']['review_mode'], mode)
        await expect(row.locator('#write-tools details')).not_to_have_attribute('open', '')
        await row.locator('#write-tools summary').click()
        await row.get_by_role('button', name='停用 写入文件').click()
        enable = row.get_by_role('button', name='启用 写入文件')
        await expect(enable).to_be_enabled(timeout=3000)
        self.assertEqual(set(self.hub.backends[sid].allowed()), set(names) - {'write_text'})
        await enable.click()
        await expect(page.locator('#dialog')).to_be_visible()
        self.assertNotIn('write_text', self.hub.backends[sid].allowed())
        await page.locator('#confirm').click()
        await expect(row.get_by_role('button', name='停用 写入文件')).to_be_enabled()
        self.assertEqual(set(self.hub.backends[sid].allowed()), set(names))
        await row.get_by_role('button', name='完整访问', exact=True).click()
        await expect(page.locator('#dialog')).to_contain_text('PowerShell')
        await expect(page.locator('#workspace')).to_have_count(0)
        await expect(row.locator('.workspace-detail')).to_be_visible()
        self.assertEqual(self.hub.backends[sid].info()['workspace']['review_mode'], 'ask')

    async def test_pending_review_approve_reject_and_clear(self):
        sid, _, folder = await self.folder()
        key = self.hub.backends[sid].local_token
        for i in (1, 2):
            result = await test_gateway.GatewayTests.rpc(self, 'tools/call', {
                'name': 'write_text', 'arguments': {'path': f'private-{i}.txt', 'text': f'PRIVATE_{i}'}}, sid=sid, key=key)
            self.assertFalse(result.get('isError'), result)
        page, root = await self.enter()
        await root.locator('nav').get_by_role('button', name='待处理').click()
        await expect(root.locator('article')).to_have_count(1)
        await expect(root.locator('article')).to_contain_text('2 条待审批')
        await root.get_by_role('button', name='查看申请').click()
        await page.locator('#dialog [data-op=review]').last.click()
        await expect(page.locator('#file-diff')).to_contain_text('PRIVATE_2')
        await expect(root.locator('main')).not_to_contain_text('private-2.txt')
        await page.locator('#dialog [data-op=reject]').click()
        await expect(root.locator('article')).to_contain_text('1 条待审批')
        await root.get_by_role('button', name='查看申请').click()
        await expect(page.locator('#file-diff')).to_contain_text('PRIVATE_1')
        self.assertEqual(list(folder.iterdir()), [])
        await page.locator('#approve').click()
        await expect(root.locator('article')).to_have_count(0)
        self.assertEqual((folder / 'private-1.txt').read_text(), 'PRIVATE_1')
        self.assertFalse((folder / 'private-2.txt').exists())
        await expect(page.locator('#file-diff')).to_have_count(0)

    async def test_review_picker_closes_when_permissions_change(self):
        sid, _, folder = await self.folder()
        for i in (1, 2):
            await test_gateway.GatewayTests.rpc(self, 'tools/call', {
                'name': 'write_text', 'arguments': {'path': f'sample-{i}.txt', 'text': 'NOT_WRITTEN'}},
                sid=sid, key=self.hub.backends[sid].local_token)
        page, root = await self.enter()
        await root.locator('.queue-link').click()
        await root.get_by_role('button', name='查看申请').click()
        await expect(page.locator('#overview-reviews')).to_be_visible()
        await self.api('tools', sid, allowed=['read_text'])
        await expect(page.locator('#overview-reviews')).to_have_count(0)
        await expect(page.locator('#dialog')).to_be_hidden()
        await expect(root.locator('article')).to_have_count(0)
        self.assertEqual(list(folder.iterdir()), [])

    async def test_stale_public_review_expires_but_local_review_survives(self):
        sid, names, folder = await self.folder()
        await self.api('public', sid, confirm=names)
        tools = self.hub.backends[sid].info()['workspace_link_tools']
        issued = await self.api('workspace-link', sid, confirm=tools)
        url = self.edge + '/session/' + issued['value'].rsplit('/', 1)[1]
        post = test_workspace.WorkspaceTests.link_client(self, url, {
            **self.host, 'Accept': 'application/json, text/event-stream'})
        await post()
        await self.api('workspace-approve', sid, nonce=issued['nonce'], confirm=tools)
        result = await post('write_text', path='public.txt', text='PRIVATE_REMOTE')
        self.assertFalse(result.get('isError'), result)
        page, root = await self.enter()
        await root.locator('nav').get_by_role('button', name='待处理').click()
        await root.get_by_role('button', name='查看申请').click()
        await expect(page.locator('#file-diff')).to_contain_text('PRIVATE_REMOTE')
        result = await test_gateway.GatewayTests.rpc(self, 'tools/call', {
            'name': 'write_text', 'arguments': {'path': 'local.txt', 'text': 'PRIVATE_LOCAL'}},
            sid=sid, key=self.hub.backends[sid].local_token)
        self.assertFalse(result.get('isError'), result)
        # Simulate a response crossing the deadline in transit. Never approve this stale view.
        expire_local = False

        async def stale_snapshot(route):
            response = await route.fetch()
            state = await response.json()
            service = next(s for s in state['servers'] if s['id'] == sid)
            service['workspace_link']['expires'] = 1
            if expire_local:
                for item in service['workspace']['pending']:
                    if not item['public']:
                        item['expires'] = 1
            await route.fulfill(response=response, json=state)

        await page.route('**/api/state', stale_snapshot)
        await expect(root.locator('.remote')).to_have_text('已过期')
        await expect(page.locator('#file-diff')).to_have_count(0)
        await expect(page.locator('#dialog')).to_be_hidden()
        await expect(root.locator('.issues')).to_contain_text('1 条待审批')
        await root.get_by_role('button', name='查看申请').click()
        await expect(page.locator('#file-diff')).to_contain_text('PRIVATE_LOCAL')
        async with page.expect_response('**/api/state'):
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await expect(page.locator('#file-diff')).to_contain_text('PRIVATE_LOCAL')
        expire_local = True
        await expect(page.locator('#file-diff')).to_have_count(0)
        await expect(root.get_by_role('button', name='查看申请')).to_have_count(0)
        self.assertEqual(list(folder.iterdir()), [])

    async def test_stale_command_clears_grant_and_queue(self):
        sid, _, _ = await self.folder()
        await self.api('tools', sid, allowed=['request_shell'])
        await self.api('public', sid, confirm=self.hub.backends[sid].allowed())
        tools = self.hub.backends[sid].info()['workspace_link_tools']
        issued = await self.api('workspace-link', sid, confirm=tools, continuous=True)
        url = self.edge + '/session/' + issued['value'].rsplit('/', 1)[1]
        post = test_workspace.WorkspaceTests.link_client(self, url, {
            **self.host, 'Accept': 'application/json, text/event-stream'})
        await post()
        await self.api('workspace-approve', sid, nonce=issued['nonce'], confirm=tools)
        page, root = await self.enter()
        row = root.locator('article').filter(has_text='文稿')
        await row.locator('button.row').click()
        call = asyncio.create_task(post('request_shell', command="Write-Output 'PRIVATE_UNAPPROVED'"))
        try:
            grant = page.locator('[data-op=grant-command]')
            await grant.click()
            await expect(page.locator('#grant-script')).to_contain_text('PRIVATE_UNAPPROVED')

            async def stale_snapshot(route):
                response = await route.fetch()
                state = await response.json()
                service = next(s for s in state['servers'] if s['id'] == sid)
                service['workspace']['pending'][0]['expires'] = 1
                await route.fulfill(response=response, json=state)

            await page.route('**/api/state', stale_snapshot)
            await expect(page.locator('#grant-script')).to_have_count(0)
            await expect(page.locator('#dialog')).to_be_hidden()
            await expect(page.locator('#full-start')).to_have_count(0)
            await expect(grant).to_have_count(0)
            await expect(page.locator('.queue.pending')).to_have_count(0)
            self.assertFalse(call.done())
            self.assertIsNone(self.hub.backends[sid].workspace.access.key)
        finally:
            await page.unroute('**/api/state')
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)

    async def test_network_detection_and_service_publication(self):
        await self.gateway()
        self.hub.tunnel = test_gateway.Tunnel(self.hub)
        self.hub.base = None
        await self.api('start')
        with (patch('gateway.tunnel.funnel.public_base', return_value=test_gateway.BASE) as detect,
              patch('gateway.tunnel.inspect_route', return_value=True),
              patch('gateway.tunnel.Foreground') as child):
            page, root = await self.enter()
            await expect(root.locator('.route')).to_contain_text('未检测到网络')
            await root.get_by_role('button', name='重新检测').click()
            await expect(root.locator('.route')).to_contain_text('未开启转发')
            detect.assert_called_once()
            row = root.locator('article').filter(has_text='demo')
            await row.locator('button.row').click()
            await row.get_by_role('button', name='开启公网访问').click()
            await expect(page.locator('#dialog')).to_contain_text('get_courses')
            self.assertFalse(self.hub.backends['demo'].grant)
            await page.locator('#confirm').click()
            await expect(root.locator('.route')).to_contain_text('复用转发')
            self.assertTrue(self.hub.backends['demo'].grant)
            await row.get_by_role('button', name='关闭公网访问').click()
            await page.locator('#confirm').click()
            await expect(row.locator('.remote')).to_have_text('未开放')
            self.assertFalse(self.hub.backends['demo'].grant)
            child.assert_not_called()

    async def test_consent_dialog_closes_on_revoke(self):
        sid, names, _ = await self.folder()
        await self.api('public', sid, confirm=names)
        link_tools = self.hub.backends[sid].info()['workspace_hybrid_link_tools']
        issued = await self.api('workspace-link', sid, confirm=link_tools, mode='hybrid')
        url = self.edge + '/session/' + issued['value'].rsplit('/', 1)[1]
        post = test_workspace.WorkspaceTests.link_client(self, url, {
            **self.host, 'Accept': 'application/json, text/event-stream'})
        await post()
        page, root = await self.enter()
        await root.get_by_role('searchbox').fill('draft_batch')
        await expect(root.locator('article')).to_have_count(1)
        await expect(root.locator('button.row')).to_have_attribute('aria-expanded', 'true')
        await expect(root.locator('.detail')).to_contain_text('临时连接的工具')
        await expect(root.locator('.detail')).to_contain_text('到期')
        await root.get_by_role('button', name='核对授权').click()
        await expect(page.locator('#access-form')).to_be_visible()
        await self.api('workspace-revoke', sid, nonce=issued['nonce'])
        await expect(page.locator('#access-form')).to_have_count(0)
        await expect(page.locator('#dialog')).to_be_hidden()
        await expect(root.locator('article')).to_have_count(0)

    async def test_link_consent_and_draft_from_queue(self):
        sid, names, folder = await self.folder()
        await self.api('public', sid, confirm=names)
        link_tools = self.hub.backends[sid].info()['workspace_hybrid_link_tools']
        issued = await self.api('workspace-link', sid, confirm=link_tools, mode='hybrid')
        url = self.edge + '/session/' + issued['value'].rsplit('/', 1)[1]
        post = test_workspace.WorkspaceTests.link_client(self, url, {
            **self.host, 'Accept': 'application/json, text/event-stream'})
        await post()
        page, root = await self.enter()
        await root.locator('nav').get_by_role('button', name='待处理').click()
        await root.get_by_role('button', name='核对授权').click()
        await expect(page.locator('#access-form')).to_contain_text('draft_batch')
        self.assertFalse(self.hub.backends[sid].grant.workspace_link.active)
        await page.locator('#confirm').click()
        await expect(root.locator('article')).to_have_count(0)
        written = await post('write_text', path='notes.txt', text='PRIVATE_DRAFT', expected_revision=0)
        self.assertFalse(written.get('isError'), written)
        await root.get_by_role('button', name='预览草稿').click()
        await expect(page.locator('#draft-files')).to_contain_text('PRIVATE_DRAFT')
        await expect(root.locator('main')).not_to_contain_text('PRIVATE_DRAFT')
        self.assertFalse((folder / 'notes.txt').exists())
        await self.api('workspace-revoke', sid, nonce=issued['nonce'])
        await expect(page.locator('#draft-files')).to_have_count(0)
        await expect(root.locator('article')).to_have_count(0)
        self.assertFalse((folder / 'notes.txt').exists())

    async def test_real_panel(self):
        await self.gateway()
        fx = self
        self.assertEqual(200, (await fx.client.get(fx.panel + '/overview.js')).status_code)
        for endpoint in (fx.local, fx.edge):
            self.assertNotEqual(200, (await fx.client.get(endpoint + '/overview.js')).status_code)
        self.assertEqual(403, (await fx.client.get(fx.panel + '/overview.js', headers={'Origin': 'https://example.test'})).status_code)
        self.assertEqual(404, (await fx.client.get(fx.panel + '/preview.js')).status_code)
        ticket = (await fx.api('ticket'))['value']
        await fx.api('start')
        page = await self.browser.new_page()
        errors, requests = [], []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('request', lambda r: requests.append(r.url.split('#')[0]))
        await page.goto(fx.panel + '/#' + ticket)
        root = page.locator('#overview-pane')
        await expect(root.get_by_role('heading', name='连接总览')).to_be_visible(timeout=3000)
        await root.get_by_role('searchbox').fill('get_courses')
        await expect(root.locator('article')).to_have_count(1)
        await root.locator('button.row').click()
        await expect(root.locator('.detail')).to_contain_text('get_courses')
        await page.locator('#local-tools > summary').click()
        await expect(page.locator('#service-sections')).to_have_attribute('data-sid', 'demo')
        await expect(page.locator('[data-op=credentials]')).to_be_visible()
        await root.get_by_role('button', name='操作记录').click()
        fx.hub.log('demo', '测试活动 <b>文字</b>')
        await expect(root.locator('.logs')).to_contain_text('<b>文字</b>')
        fx.hub.admin_token = 'rotated'
        await expect(page.locator('#locked')).to_be_visible()
        await expect(root).to_be_hidden()
        await expect(root.locator('main')).to_have_count(0)
        self.assertTrue(all(url.startswith(fx.panel + '/') for url in requests))
        self.assertEqual({'state', 'redeem'}, {u.split('/api/')[1] for u in requests if '/api/' in u})
        self.assertEqual([], errors)

    async def test_legacy_environment_cannot_restore_old_console(self):
        await self.gateway(classic=True)
        self.assertEqual(200, (await self.client.get(self.panel + '/overview.js')).status_code)
        page, root = await self.enter()
        await expect(page.locator('#workspace, #servers, #folder-list')).to_have_count(0)
        await expect(root.get_by_role('button', name='退出网关')).to_be_visible()

    async def test_shared_mcp_and_skill_inherit_override_and_public_link(self):
        sid, names, _ = await self.folder()
        await self.api('start')
        page, root = await self.enter()
        await page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {}}})")
        button = lambda label: root.get_by_role('button', name=label, exact=True)
        await button('全局扩展').click()
        demo = root.locator('li.dp-library-item').filter(has_text='demo')
        await demo.get_by_role('button', name='启用').click()
        await button('确认启用').click()
        await expect(demo.get_by_role('button', name='启用')).to_have_attribute('aria-pressed', 'true')
        await root.locator('textarea').fill('---\nname: summary\ndescription: 摘要\n---\nPRIVATE_SUMMARY')
        await button('导入 Skill').click()
        await expect(root.locator('textarea')).to_have_value('')
        skill = root.locator('li.dp-library-item').filter(has_text='summary')
        await skill.get_by_role('button', name='启用').click()
        await button('确认启用').click()
        await expect(skill.get_by_role('button', name='启用')).to_have_attribute('aria-pressed', 'true')
        for width in (320, 1440):
            await page.set_viewport_size({'width': width, 'height': 860})
            self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), width)
        await button('创建全局入口').click()
        global_row = root.locator('article[data-sid="global_mcp"]')
        await expect(global_row.locator('button.row')).to_have_attribute('aria-expanded', 'true')
        await expect(global_row.locator('#ws-profiles')).to_have_count(0)
        await global_row.get_by_role('button', name='开启公网访问').click()
        await expect(page.locator('#dialog')).to_contain_text('summary')
        await page.locator('#confirm').click()
        await global_row.get_by_role('button', name='生成连接地址').click()
        async with page.expect_response('**/api/workspace-link') as request:
            await page.locator('#confirm').click()
        link = await (await request.value).json()
        post = test_workspace.WorkspaceTests.link_client(self, self.edge + '/session/' + link['value'].rsplit('/', 1)[1], {
            **self.host, 'Accept': 'application/json, text/event-stream'})
        shared = [t['name'] for t in (await post())['tools']]
        self.assertEqual(len(shared), 4)
        self.assertEqual(set(n for n in shared if not n.startswith('mcp_demo__')), {'read_skill','list_skills'})
        async def read_skill():
            response = await self.client.post(self.edge + '/session/' + link['value'].rsplit('/', 1)[1],
                headers={**self.host,'Accept':'application/json, text/event-stream'},
                json={'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'read_skill','arguments':{'name':'summary'}}})
            return response.json()['result']
        self.assertTrue((await read_skill())['isError'])
        await page.locator('#link-approve').click()
        await expect(page.locator('#access-form')).to_contain_text('summary')
        await expect(page.locator('#grant-full')).to_have_count(0)
        await page.locator('#confirm').click()
        await expect(global_row.locator('.remote')).to_have_text('已授权')
        await expect(page.get_by_role('button', name='复制 Skill 提示词')).to_be_visible()
        self.assertIn('PRIVATE_SUMMARY', (await read_skill())['content'][0]['text'])
        await button('本地工作区').click()
        item = root.locator(f'article[data-sid="{sid}"]')
        await item.locator('button.row').click()
        await item.locator('.extensions summary').click()
        await expect(skill.get_by_role('button', name='继承')).to_have_attribute('aria-pressed', 'true')
        await skill.get_by_role('button', name='关闭').click()
        await button('确认关闭').click()
        await expect(skill.get_by_role('button', name='关闭')).to_have_attribute('aria-pressed', 'true')
        self.assertNotIn('read_skill', self.hub.backends[sid].allowed())
        self.assertTrue(self.hub.backends['global_mcp'].grant)
        await skill.get_by_role('button', name='继承').click()
        await button('确认启用').click()
        await expect(skill.get_by_role('button', name='继承')).to_have_attribute('aria-pressed', 'true')
        self.assertIn('read_skill', self.hub.backends[sid].allowed())
        await button('全局扩展').click()
        await demo.get_by_role('button', name='关闭').click()
        await button('确认关闭').click()
        await expect(demo.get_by_role('button', name='关闭')).to_have_attribute('aria-pressed', 'true')
        self.assertIsNone(self.hub.backends['global_mcp'].grant)
        self.assertEqual(set(self.hub.backends[sid].allowed()), set(names) | {'list_skills','read_skill'})
        await expect(root).not_to_contain_text('PRIVATE_SUMMARY')

    async def test_skill_import_preserves_input_on_concurrent_library_change(self):
        await self.gateway()
        page, root = await self.enter()
        await root.get_by_role('button', name='全局扩展').click()
        content = '---\nname: progress\ndescription: 项目进展\n---\nPRIVATE_INSTRUCTIONS'
        text = root.locator('textarea')
        await root.locator('input[type=file]').set_input_files({
            'name': 'SKILL.md', 'mimeType': 'text/markdown', 'buffer': b'\xff\xfe\x80'
        })
        await expect(root).to_contain_text('请使用 UTF-8 编码')
        await expect(text).to_have_value('')
        await text.fill(content)

        async def concurrent_edit(route):
            lib = self.hub.library
            await lib.update({'action': 'set', 'revision': lib.revision, 'key': 'mcp:demo', 'mode': 'on'})
            await route.continue_()

        await page.route('**/api/library', concurrent_edit, times=1)
        save = root.get_by_role('button', name='导入 Skill', exact=True)
        async with page.expect_response('**/api/library') as pending:
            await save.click()
        self.assertEqual((await pending.value).status, 409)
        await expect(root.locator('li.dp-library-item').filter(has_text='demo').get_by_role('button', name='启用')).to_have_attribute('aria-pressed', 'true')
        await expect(text).to_have_value(content)
        await save.click()
        await expect(text).to_have_value('')
        self.assertEqual(set(self.hub.library.settings.skills), {'progress'})
        self.assertNotIn('PRIVATE_INSTRUCTIONS', str(await self.api('state')))

    async def test_large_toolset_lifecycle_and_shutdown_stay_accessible(self):
        from mcp import types
        sid, _, _ = await self.folder()
        page, root = await self.enter()
        row = root.locator('article[data-sid="demo"]')
        await row.get_by_role('button', name='启动服务').click()
        await expect(row.locator('.status')).to_have_text('运行中')
        backend = self.hub.backends['demo']
        backend.tools = {name: types.Tool(name=name,inputSchema={'type':'object'}) for name in (f'demo_tool_{i:03d}' for i in range(200))}
        backend.permissions(list(backend.tools))
        await row.locator('button.row').click()
        group = row.locator('.toolset')
        await expect(group.locator('summary')).to_contain_text('200 / 200')
        await expect(group.locator('code').last).to_be_hidden()
        await group.locator('summary').click()
        await expect(group.locator('code')).to_have_count(200)
        self.assertTrue(await group.locator('.dp-svc-scroll').evaluate('e => e.clientHeight <= 240 && e.scrollHeight > e.clientHeight'))
        quit_button = root.get_by_role('button', name='退出网关')
        for width in (1440, 921, 920, 861, 860, 320):
            await page.set_viewport_size({'width': width, 'height': 740})
            if width >= 861:
                headings = await root.locator('.grid.th > span').evaluate_all('xs => xs.map(x => x.getBoundingClientRect().left)')
                self.assertEqual(len(headings), 4)
                for item in await root.locator('button.grid.row').all():
                    positions = await item.locator(':scope > span').evaluate_all('xs => xs.slice(0, 4).map(x => x.getBoundingClientRect().left)')
                    self.assertEqual(len(positions), 4)
                    for expected, actual in zip(headings, positions):
                        self.assertAlmostEqual(expected, actual, delta=1)
            await page.evaluate('scrollTo(0,document.body.scrollHeight)')
            await expect(quit_button).to_be_in_viewport()
            self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), width)
        await group.locator('summary').click()
        await row.locator('button.row').click()
        await row.get_by_role('button', name='停止', exact=True).click()
        await expect(row.get_by_role('button', name='启动服务')).to_be_enabled()
        work = root.locator(f'article[data-sid="{sid}"]')
        await work.locator('button.row').click()
        for block in ('#agent-tools', '#write-tools'):
            await expect(work.locator(block + ' .dp-svc-scroll')).to_be_hidden()
            await work.locator(block + ' summary').click()
            await expect(work.locator(block + ' .dp-svc-scroll')).to_be_visible()
            await work.locator(block + ' summary').click()
        self.assertTrue(await work.evaluate('e => e.querySelector(".dp-svc-quick").getBoundingClientRect().top < e.querySelector("#ws-profiles").getBoundingClientRect().top && e.querySelector("#ws-profiles").getBoundingClientRect().top < e.querySelector("#write-tools").getBoundingClientRect().top'))
        await quit_button.click()
        await page.keyboard.press('Escape')
        self.assertFalse(self.hub.shutdown.is_set())
        await quit_button.click()
        await page.locator('#confirm').click()
        await expect(page.locator('#locked h1')).to_have_text('网关已退出')
        self.assertTrue(self.hub.shutdown.is_set())

    async def test_full_from_paused_and_waiting_fixed_preview(self):
        page = await self.browser.new_page(viewport={'width': 320, 'height': 720})
        page.set_default_timeout(4000)
        await page.goto((ROOT / 'web/preview.html').as_uri())
        lab = page.locator('article[data-sid="lab"]')
        await lab.locator('button.row').click()
        full = lab.get_by_role('button', name='完整访问', exact=True)
        phase = lab.locator('.dp-fixed-tag')
        await full.click()
        await page.get_by_role('button', name='模拟恢复', exact=True).click()
        await page.get_by_role('button', name='模拟开启完整访问', exact=True).click()
        await expect(phase).to_have_text('已生效')
        await expect(full).to_have_attribute('aria-pressed', 'true')
        await lab.get_by_role('button', name='重启', exact=True).click()
        await page.get_by_role('button', name='模拟重启').click()
        await expect(full).to_have_attribute('aria-pressed', 'false')
        await expect(phase).to_have_text('等待本机批准')
        await full.click()
        await page.get_by_role('button', name='模拟开启完整访问', exact=True).click()
        await expect(phase).to_have_text('已生效')
        await expect(full).to_have_attribute('aria-pressed', 'true')

    async def test_fixed_preview_restart_and_explicit_stop(self):
        page = await self.browser.new_page(viewport={'width': 320, 'height': 720})
        page.set_default_timeout(4500)
        urls = []
        page.on('request', lambda req: urls.append(req.url))
        await page.goto((ROOT / 'web/preview.html').as_uri())
        lab = page.locator('article[data-sid="lab"]')
        await lab.locator('button.row').click()
        phase = lab.locator('.dp-fixed-tag')

        async def simulate(action, label, policy=None):
            await lab.get_by_role('button', name=action, exact=True).click()
            dialog = page.locator('dialog')
            if policy:
                await dialog.locator('select').select_option(policy)
            await dialog.get_by_role('button', name='模拟' + label, exact=True).click()

        await expect(phase).to_have_text('已暂停')
        await simulate('恢复连接', '恢复')
        await expect(phase).to_have_text('已生效')
        await simulate('重启', '重启')
        await expect(phase).to_have_text('等待本机批准')
        await simulate('允许本次访问', '允许访问')
        await simulate('恢复设置', '保存策略', 'auto')
        await simulate('重启', '重启')
        await expect(phase).to_have_text('已生效')
        await simulate('停止', '停止')
        await simulate('启动服务', '启动')
        await expect(phase).to_have_text('已暂停')
        await simulate('恢复连接', '恢复')
        await simulate('恢复设置', '保存策略', 'manual')
        await simulate('重启', '重启')
        await expect(phase).to_have_text('待恢复')
        self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), 320)
        self.assertTrue(all(url.startswith('file:') for url in urls))

    async def test_detect_network_without_losing_address_form(self):
        await self.gateway()
        self.hub.tunnel = test_gateway.Tunnel(self.hub)
        self.hub.base = None
        await self.api('start')
        with (patch('gateway.tunnel.funnel.public_base', return_value=test_gateway.BASE) as detect,
              patch('gateway.tunnel.inspect_route', return_value=True),
              patch('gateway.tunnel.Foreground') as child):
            page, root = await self.enter()
            await root.get_by_role('button', name='固定地址', exact=True).click()
            await root.get_by_role('button', name='添加固定地址').first.click()
            name = root.get_by_placeholder('例如：日常研发工作区')
            await name.fill('常用工具')
            await root.get_by_role('button', name='重新检测').click(timeout=2500)
            await expect(root.locator('.notice')).to_have_count(0)
            await expect(name).to_have_value('常用工具')
            detect.assert_called_once()
            child.assert_not_called()
            self.assertFalse(self.hub.addresses.active)

    async def test_named_addresses_preview(self):
        page = await self.browser.new_page(viewport={'width': 1340, 'height': 900})
        page.set_default_timeout(5000)
        urls, errors = [], []
        page.on('request', lambda req: urls.append(req.url))
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        await page.goto((ROOT / 'web/preview.html').as_uri())
        button = lambda name: page.get_by_role('button', name=name, exact=True)
        await button('固定地址').click()
        rows = page.locator('.dp-addr-row')
        await expect(rows).to_have_count(2)
        for width in (1340, 320):
            await page.set_viewport_size({'width': width, 'height': 800})
            self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), width)
            self.assertTrue(await page.locator('.dp-addr-switch-thumb').evaluate_all("""thumbs =>
                thumbs.length === 2 && thumbs.every(t => {
                  const b = t.parentElement.getBoundingClientRect(), r = t.getBoundingClientRect();
                  return b.left < r.left && r.right < b.right;
                })"""))
        await button('编辑').first.click()
        await button('设为主要').click()
        name = page.get_by_placeholder('例如：日常研发工作区')
        await name.fill('离线案例')
        for width in (1340, 320):
            await page.set_viewport_size({'width': width, 'height': 800})
            self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), width)
        await button('保存修改').click()
        await expect(page.locator('dialog')).to_contain_text('主工作区：前端实验室')
        await page.keyboard.press('Escape')
        await expect(name).to_have_value('离线案例')
        await button('保存修改').click()
        await button('模拟保存').click()
        await expect(rows.first).to_contain_text('离线案例')
        await button('复制地址').first.click()
        await expect(page.locator('dialog')).to_contain_text('demo-only.example.invalid/dev-main/')
        await page.keyboard.press('Escape')
        await rows.last.get_by_role('switch').click()
        await button('模拟启用').click()
        await button('确认完整访问').click()
        await button('模拟确认完整访问').click()
        await expect(rows.last).to_contain_text('完整访问已开启')
        await button('重置密钥').last.click()
        await button('模拟重置密钥').click()
        await expect(rows.last).to_contain_text('已暂停')
        await button('删除').last.click()
        await button('模拟删除').click()
        await expect(rows).to_have_count(1)
        self.assertFalse(errors)
        self.assertTrue(urls and all(url.startswith('file:') for url in urls))

    async def test_offline_preview(self):
        page = await self.browser.new_page()
        urls = []
        page.on('request', lambda req: urls.append(req.url))
        await page.goto((ROOT / 'web/preview.html').as_uri())
        for width in (1440, 1024, 768, 390, 320):
            await page.set_viewport_size({'width': width, 'height': 800})
            await expect(page.locator('article')).to_have_count(5)
            self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), width)
        await page.get_by_role('button', name='全局扩展').click()
        await expect(page.locator('input[type=file]')).to_have_count(0)
        await page.locator('textarea').fill('---\nname: sample-skill\ndescription: 演示\n---\nDEMO_ONLY')
        await page.get_by_role('button', name='导入 Skill', exact=True).click()
        await expect(page.locator('textarea')).to_have_value('')
        await expect(page.locator('.dp-library-item').filter(has_text='sample-skill')).to_be_visible()
        await page.get_by_role('button', name='连接总览').click()
        select = page.get_by_label('模拟场景')
        for key, label in [('waiting', '待本机确认'), ('error', '转发异常'), ('empty', '暂无授权')]:
            await select.select_option(key)
            await expect(page.locator('.route')).to_contain_text(label)
        await select.select_option('active')
        await page.locator('nav').get_by_role('button', name='待处理').click()
        await expect(page.locator('article')).to_have_count(1)
        await page.get_by_role('button', name='MCP 服务').click()
        await expect(page.locator('article')).to_have_count(3)
        await page.get_by_role('button', name='连接总览').click()
        await select.select_option('multi')
        await page.locator('nav').get_by_role('button', name='待处理').click()
        await expect(page.locator('article')).to_have_count(3)
        first = page.locator('article').first
        await expect(first.locator('.issues li')).to_have_count(2)
        await first.locator('button.row').click()
        await expect(first.locator('.detail')).to_contain_text('draft_batch')
        for width in (320, 390, 768, 1024, 1440):
            await page.set_viewport_size({'width': width, 'height': 800})
            self.assertLessEqual(await page.evaluate('document.documentElement.scrollWidth'), width)
        await first.get_by_role('button', name='预览草稿').click()
        await expect(page.locator('dialog')).to_contain_text('离线演示')
        await page.keyboard.press('Escape')
        await expect(first.locator('.issues li')).to_have_count(2)
        await first.get_by_role('button', name='预览草稿').click()
        await page.get_by_role('button', name='模拟应用').click()
        await expect(first.locator('.issues li')).to_have_count(1)
        await page.get_by_role('searchbox').fill('验证失败')
        await expect(page.locator('article')).to_have_count(1)
        await expect(page.locator('article')).to_contain_text('403')
        await page.get_by_role('searchbox').clear()
        await first.locator('button.row').click()
        await first.get_by_role('button', name='停止', exact=True).click()
        await page.get_by_role('button', name='模拟停止').click()
        await expect(page.locator('article')).to_have_count(2)
        await expect(page.locator('main')).not_to_contain_text('项目笔记')
        self.assertTrue(all(url.startswith('file:') for url in urls))


if __name__ == '__main__':
    unittest.main()
