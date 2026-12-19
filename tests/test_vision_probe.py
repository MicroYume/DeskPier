"""Synthetic-only image transport trials, through the real MCP listeners."""

import asyncio
import base64
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import jsonschema
from mcp import types

from gateway.workspace.image import validate_png

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc
else:
    from test_workspace_draft_mcp import WorkspaceRpc


@unittest.skipUnless(os.name == 'nt', 'Windows workspace')
class VisionProbeTests(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def initialize(self, url):
        return (await self.rpc('initialize', {
            'clientInfo': {'name': 'synthetic', 'version': '1'},
            'protocolVersion': '2025-11-25', 'capabilities': {},
        }, url=url))['capabilities']

    async def probe(self, url, channel):
        result = await self.rpc('tools/call', {
            'name': 'vision_probe', 'arguments': {'channel': channel},
        }, url=url)
        self.assertFalse(result.get('isError'), result)
        types.CallToolResult.model_validate(result)
        listing = next(t for t in await self.list_at(url) if t['name'] == 'vision_probe')
        jsonschema.validate(result['structuredContent'], listing['outputSchema'])
        text = next(b['text'] for b in result['content'] if b['type'] == 'text')
        self.assertEqual(json.loads(text), result['structuredContent'])
        self.assertNotRegex(text, r'base64|answer|nonce|/session/|[红黄蓝绿紫黑圆菱方角]')
        return result

    async def resource_error(self, url, uri):
        r = await self.client.post(url, headers={'Host': urlsplit(self.hub.base).netloc,
                                   'Accept': 'application/json, text/event-stream'},
                                   json={'jsonrpc': '2.0', 'id': 4, 'method': 'resources/read', 'params': {'uri': uri}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['error']['code'], -32002)
        self.assertNotIn(uri, r.text)

    async def fetch(self, uri, method='GET', **headers):
        parsed = urlsplit(uri)
        self.assertEqual(parsed.scheme + '://' + parsed.netloc, self.hub.base)
        return await self.client.request(method, self.edge + parsed.path,
                                         headers={'Host': parsed.netloc, **headers})

    async def test_mcp_blind_card_exact_blob_and_local_answer_only(self):
        self.assertNotIn('vision_probe', self.backend.allowed())
        _, url, _ = await self.issue(mode='standard', tools=['vision_probe'])
        self.assertIn('resources', await self.initialize(url))
        self.assertEqual((await self.rpc('resources/list', url=url))['resources'], [])
        self.assertEqual((await self.rpc('resources/templates/list', url=url))['resourceTemplates'], [])
        reply = await self.probe(url, 'mcp')
        self.assertEqual([x['type'] for x in reply['content']], ['resource_link', 'text', 'image'])
        resource, _, image = reply['content']
        uri = resource['uri']
        self.assertEqual(uri, reply['structuredContent']['uri'])
        self.assertEqual(reply['structuredContent']['content_delivery'], 'mcp_image')
        self.assertTrue(uri.startswith('deskpier-probe://view/'))
        self.assertEqual(resource['mimeType'], 'image/png')
        self.assertEqual(resource['size'], len(base64.b64decode(image['data'])))
        clean = validate_png('data:image/png;base64,' + image['data'])
        self.assertEqual(clean['data'], image['data'])
        for key in ('width', 'height'):
            self.assertEqual(clean[key], reply['structuredContent'][key])
        data = await self.rpc('resources/read', {'uri': uri}, url=url)
        self.assertEqual(data['contents'], [{'uri': uri, 'mimeType': 'image/png', 'blob': image['data']}])
        state = await self.api('state')
        self.assertNotIn(uri, str(state))
        self.assertNotIn(image['data'][:80], str(state))
        self.assertIn('图传 A', str(state['logs']))
        self.assertIn('resources/read', str(state['logs']))
        self.assertTrue(any(reply['structuredContent']['card_id'] in e['event'] and '答案' in e['event']
                            for e in state['logs']))
        self.assertIsNone(self.backend.workspace.screen)
        self.assertFalse(self.backend.workspace.pending)

    async def test_denied_calls_no_answer_or_fallback_to_desktop(self):
        _, url, _ = await self.issue(mode='standard', tools=['read_text'])
        self.assertNotIn('resources', await self.initialize(url))
        self.assertIn('error', await self.call_at(url, 'vision_probe', channel='mcp'))
        await self.api('private')
        issued, url, _ = await self.issue(mode='standard', tools=['vision_probe'], approve=False)
        await self.list_at(url)
        self.assertIn('error', await self.call_at(url, 'vision_probe', channel='https'))
        await self.api('workspace-approve', nonce=issued['nonce'], confirm=['vision_probe'], mode='standard')
        for args in ({}, {'channel': 'file'}, {'channel': 'https', 'path': 'hello.txt'},
                     {'channel': 'mcp', 'image': 'user-image'}, {'channel': 'https', 'url': 'https://example.org'}):
            result = await self.rpc('tools/call', {'name': 'vision_probe', 'arguments': args}, url=url)
            self.assertTrue(result['isError'])
        self.assertTrue((await self.rpc('tools/call', {'name': 'vision_probe',
                             'arguments': {'channel': 'https'}}, local=True))['isError'])
        self.assertNotIn('答案', str((await self.api('state'))['logs']))
        self.assertFalse(self.backend.workspace.pending)

    async def test_https_text_only_head_does_not_spend_one_get(self):
        _, url, _ = await self.issue(mode='hybrid', tools=['vision_probe', 'read_text', 'write_text', 'edit_text'])
        reply = await self.probe(url, 'https')
        self.assertEqual([x['type'] for x in reply['content']], ['text'])
        uri = reply['structuredContent']['uri']
        self.assertRegex(uri, r'^https://gateway\.example\.ts\.net:8443/vision-probe/[A-Za-z0-9_-]{43}\.png$')
        path = urlsplit(uri).path
        self.assertEqual((await self.client.get(self.local + path)).status_code, 404)
        self.assertEqual((await self.client.get(self.edge + path)).status_code, 404)
        self.assertEqual((await self.client.get(self.edge + path + '?key=1', headers={'Host': urlsplit(uri).netloc})).status_code, 404)
        self.assertEqual((await self.fetch(uri, 'POST')).status_code, 404)
        head = await self.fetch(uri, 'HEAD')
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.content, b'')
        responses = await asyncio.gather(*(self.fetch(uri) for _ in range(4)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 404, 404, 404])
        r = next(r for r in responses if r.status_code == 200)
        self.assertEqual(r.headers['content-type'], 'image/png')
        self.assertEqual(r.headers['cache-control'], 'no-store')
        self.assertEqual(r.headers['referrer-policy'], 'no-referrer')
        self.assertEqual(int(head.headers['content-length']), len(r.content))
        validate_png('data:image/png;base64,' + base64.b64encode(r.content).decode())
        logs = str((await self.api('state'))['logs'])
        self.assertIn('图传 B', logs)
        self.assertIn('GET', logs)
        self.assertNotIn(path, logs)
        self.assertNotIn(path.split('/')[-1].split('.')[0], logs)

    async def test_bound_to_caller_replacement_revocation_expiry(self):
        issued, url, _ = await self.issue(mode='standard', tools=['vision_probe'])
        local = await self.rpc('tools/call', {'name': 'vision_probe', 'arguments': {'channel': 'mcp'}}, local=True)
        await self.resource_error(url, local['structuredContent']['uri'])
        await self.resource_error(url, 'file:///hello.txt')
        a = (await self.probe(url, 'mcp'))['structuredContent']['uri']
        b = (await self.probe(url, 'https'))['structuredContent']['uri']
        with patch('gateway.workspace.vision_probe.monotonic', return_value=10**12):
            await self.resource_error(url, a)
            self.assertEqual((await self.fetch(b)).status_code, 404)
        a = (await self.probe(url, 'mcp'))['structuredContent']['uri']
        b = (await self.probe(url, 'https'))['structuredContent']['uri']
        a2 = (await self.probe(url, 'mcp'))['structuredContent']['uri']
        b2 = (await self.probe(url, 'https'))['structuredContent']['uri']
        await self.resource_error(url, a)
        self.assertEqual((await self.fetch(b)).status_code, 404)
        self.assertEqual((await self.fetch(b2, 'HEAD')).status_code, 200)
        await self.api('workspace-revoke', nonce=issued['nonce'])
        self.assertEqual((await self.fetch(b2)).status_code, 404)
        issued = await self.api('workspace-link', confirm=['vision_probe'], mode='standard')
        new = self.edge + urlsplit(issued['value']).path
        await self.list_at(new)
        await self.api('workspace-approve', nonce=issued['nonce'], confirm=['vision_probe'], mode='standard')
        await self.resource_error(new, a2)
        self.assertEqual((await self.fetch(b2)).status_code, 404)
        b3 = (await self.probe(new, 'https'))['structuredContent']['uri']
        self.backend.grant.workspace_link.expires = 0
        self.assertEqual((await self.fetch(b3)).status_code, 404)

    @unittest.skipUnless(os.getenv('GATEWAY_EDGE_TEST') == '1', 'Optional Edge + Playwright test')
    async def test_edge_opt_in_copy_prompt_and_check_answer_without_screen_share(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api('ticket'))['value']
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge', headless=True)
            page = await browser.new_page(viewport={'width': 360, 'height': 800})
            page.set_default_timeout(5000)
            await page.add_init_script('''Object.defineProperty(navigator, 'clipboard', {value:{
                writeText:async text=>{window.copied=text}}})''')
            await page.goto(self.panel + '/#' + ticket)
            await self.expand_workspace(page)
            panel = page.locator('#vision-trial')
            await expect(panel).to_contain_text('图传盲测 · 未开启')
            await expect(page.get_by_role('button', name='复制图传盲测提示词')).to_have_count(0)
            await page.locator('summary').filter(has_text='后台与审批能力').click()
            await page.get_by_role('button', name='启用 图传盲测', exact=True).click()
            await expect(page.locator('#dialog')).to_contain_text('不截屏')
            await page.get_by_role('button', name='确认修改', exact=True).click()
            await expect(page.get_by_role('button', name='停用 图传盲测', exact=True)).to_be_visible()
            self.assertNotIn('request_screenshot', self.backend.allowed())
            self.assertNotIn('request_shell', self.backend.allowed())
            await expect(panel).to_contain_text('等待连接')
            issued, url, _ = await self.issue(mode='standard', tools=['vision_probe'], approve=False)
            await self.list_at(url)
            await expect(panel).to_contain_text('等待批准')
            await expect(page.get_by_role('button', name='复制图传盲测提示词')).to_have_count(0)
            await self.api('workspace-approve', nonce=issued['nonce'], confirm=['vision_probe'], mode='standard')
            await expect(panel).to_contain_text('A · MCP：未调用')
            await expect(panel).to_contain_text('B · HTTPS：未调用')
            await panel.get_by_role('button', name='复制图传盲测提示词').click()
            copied = await page.evaluate('window.copied')
            for word in ('vision_probe', '"mcp"', '"https"'):
                self.assertIn(word, copied)
            self.assertNotIn(issued['value'], copied)
            self.assertNotIn('request_screenshot', copied)
            a = (await self.probe(url, 'mcp'))['structuredContent']
            b = (await self.probe(url, 'https'))['structuredContent']
            await expect(panel).to_contain_text(a['card_id'] + ' · 已返回图片块')
            await expect(panel).to_contain_text(b['card_id'] + ' · 已生成地址')
            await self.rpc('resources/read', {'uri': a['uri']}, url=url)
            await self.fetch(b['uri'], 'HEAD')
            await expect(panel).to_contain_text('收到 HEAD')
            await self.fetch(b['uri'])
            await expect(panel).to_contain_text('收到 resources/read')
            await expect(panel).to_contain_text('收到 GET')
            await expect(panel).not_to_contain_text(b['uri'])
            await expect(panel).not_to_contain_text('从左到右')
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await page.get_by_role('button', name='操作记录').click()
            logs = page.locator('[aria-label="操作记录列表"]')
            for item in (a, b):
                await expect(logs).to_contain_text(item['card_id'] + ' 答案')
                await expect(logs).not_to_contain_text(item['uri'])
            await expect(logs).to_contain_text('收到 GET')
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await browser.close()

    async def test_panel_evidence_is_per_link_not_screen_or_local_activity(self):
        issued, url, _ = await self.issue(mode='standard', tools=['vision_probe'])

        async def evidence():
            servers = (await self.api('state'))['servers']
            link = next(b['workspace_link'] for b in servers if b['id'] == self.sid)
            return (link or {}).get('vision_probe', {})

        self.assertEqual(await evidence(), {})
        a = (await self.probe(url, 'mcp'))['structuredContent']
        b = (await self.probe(url, 'https'))['structuredContent']
        expected = {k: {'card_id': item['card_id'], 'stage': 'issued'} for k, item in [('mcp', a), ('https', b)]}
        self.assertEqual(await evidence(), expected)
        await self.rpc('tools/call', {'name': 'vision_probe', 'arguments': {'channel': 'mcp'}}, local=True)
        await self.resource_error(url, 'file:///no-card')
        self.assertEqual(await evidence(), expected)
        await self.rpc('resources/read', {'uri': a['uri']}, url=url)
        await self.fetch(b['uri'], 'HEAD')
        expected['mcp']['stage'] = 'resources/read'
        expected['https']['stage'] = 'HEAD'
        self.assertEqual(await evidence(), expected)
        await self.fetch(b['uri'])
        self.assertEqual((await self.fetch(b['uri'], 'HEAD')).status_code, 404)
        expected['https']['stage'] = 'GET'
        self.assertEqual(await evidence(), expected)
        next_b = (await self.probe(url, 'https'))['structuredContent']
        expected['https'] = {'card_id': next_b['card_id'], 'stage': 'issued'}
        self.assertEqual(await evidence(), expected)
        await self.api('workspace-revoke', nonce=issued['nonce'])
        self.assertEqual(await evidence(), {})
        await self.api('workspace-link', confirm=['vision_probe'], mode='standard')
        self.assertEqual(await evidence(), {})

    async def test_private_revokes_public_cards_only_and_stop_clears_local(self):
        _, url, _ = await self.issue(mode='standard', tools=['vision_probe'])
        local = await self.rpc('tools/call', {'name': 'vision_probe', 'arguments': {'channel': 'mcp'}}, local=True)
        uri = local['structuredContent']['uri']
        await self.probe(url, 'mcp')
        b = (await self.probe(url, 'https'))['structuredContent']['uri']
        trial = self.backend.workspace.vision
        await self.api('private')
        self.assertEqual((await self.fetch(b)).status_code, 404)
        self.assertEqual(list(trial.cards), [(False, 'mcp')])
        result = await self.rpc('resources/read', {'uri': uri}, local=True)
        self.assertEqual(result['contents'][0]['blob'], local['content'][2]['data'])
        await self.api('stop')
        self.assertFalse(trial.cards)

    async def test_expiry_actively_drops_png_and_cancelled_timers_do_not_kill_new_cards(self):
        _, url, _ = await self.issue(mode='standard', tools=['vision_probe'])
        trial = self.backend.workspace.vision
        with patch('gateway.workspace.vision_probe.TTL', 1):
            await self.probe(url, 'https')
            await self.probe(url, 'mcp')
        uri = (await self.probe(url, 'https'))['structuredContent']['uri']
        await asyncio.sleep(1.1)
        self.assertEqual(list(trial.cards), [(True, 'https')])
        self.assertEqual((await self.fetch(uri)).status_code, 200)
        self.assertFalse(trial.cards)
        uri = (await self.probe(url, 'https'))['structuredContent']['uri']
        await self.api('tools', allowed=['read_text'])
        self.assertFalse(trial.cards)
        self.assertEqual((await self.fetch(uri)).status_code, 404)
