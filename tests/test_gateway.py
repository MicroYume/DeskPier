import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from gateway.adapters import gemini_course_list, uses_xuexitong
from gateway.config import ROOT, Service, Store, UserError
from gateway.runtime import Hub, SERVER_VERSION
from gateway.server import bind, serve
from gateway.tunnel import Tunnel

BASE = "https://gateway.example.ts.net:8443"
CALLBACK = "https://oauth-redirect.googleusercontent.com/r/test-project"
RESOURCE = "/mcp/demo"


def headers(key):
    return {
        "Authorization": ("Bearer " + key if key else "invalid"),
        "Accept": "application/json, text/event-stream",
    }


class CourseResultTests(unittest.TestCase):
    def test_empty_and_single_course_lists(self):
        empty = gemini_course_list(types.CallToolResult(content=[]))
        self.assertEqual(
            json.loads(empty.content[0].text),
            {"total_records": 0, "unique_course_count": 0, "active_records": 0, "courses": []},
        )
        row = {"course_id": "01", "class_id": 5, "name": "模拟课程"}
        block = types.TextContent(type="text", text=json.dumps(row))
        single = gemini_course_list(types.CallToolResult(content=[block], _meta={"source": "test"}))
        self.assertEqual(single.meta, {"source": "test"})
        self.assertEqual(
            json.loads(single.content[0].text),
            {"total_records": 1, "unique_course_count": 1, "courses": [row]},
        )

    def test_never_drop_unexpected_blocks_or_change_errors(self):
        row = types.TextContent(type="text", text='{"course_id":1,"class_id":5}')
        for result in (
            types.CallToolResult(content=[row], isError=True),
            types.CallToolResult(content=[row], structuredContent={"other": 1}),
            types.CallToolResult(content=[row, types.TextContent(type="text", text="unreadable")]),
            types.CallToolResult(content=[row, types.TextContent(type="text", text="{}")]),
            types.CallToolResult(
                content=[row, types.ImageContent(type="image", data="", mimeType="image/png")]
            ),
            types.CallToolResult(content=[row.model_copy(update={"meta": {"source": "test"}})]),
        ):
            with self.subTest(result=result):
                self.assertIs(gemini_course_list(result), result)


class ConfigTests(unittest.TestCase):
    def test_fresh_install_and_adapters(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "servers.json")
            self.assertEqual(list(store.settings.servers), ["demo"])
            demo = store.settings.servers["demo"]
            self.assertTrue(demo.enabled)
            self.assertFalse(demo.public)
            self.assertEqual(demo.command, "{python}")
            self.assertEqual(demo.allowed_tools, ["get_courses", "get_todos"])
            self.assertTrue(uses_xuexitong("superstar_checker", demo))
            self.assertFalse(uses_xuexitong("other", demo))
            self.assertTrue(uses_xuexitong("other", Service(command="example", adapter="xuexitong")))
            self.assertFalse(
                uses_xuexitong("superstar_checker", Service(command="example", adapter="standard"))
            )

    def test_json_validation(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "servers.json")
            original = store.path.read_bytes()
            for raw in (
                '{"mcpServers":{"a":{"args":[],"args":[]}}}',
                '{"mcpServers":{"a":{},"a":{}}}',
                '{"mcpServers":{"../a":{}}}',
                '{"mcpServers":{}}',
                "{}",
                None,
                "x" * 48001,
            ):
                with self.assertRaises(UserError):
                    store.preview_json(raw)
            for entry in (
                {"url": "https://example.test/PRIVATE"},
                {"type": "http"},
                {"public": True},
                {"allowed_tools": ["unsafe"]},
                {"enabled": True},
                {"adapter": "xuexitong"},
                {"command": " "},
                {"env": {"A=B": "PRIVATE"}},
                {"args": "PRIVATE"},
                {"args": ["PRIVATE\x00"]},
                {"env_vars": [1]},
                {"codex": "PRIVATE"},
            ):
                raw = json.dumps({"mcpServers": {"bad": {"command": "PRIVATE", **entry}}})
                preview = store.preview_json(raw)
                self.assertTrue(preview[0]["reason"])
                self.assertNotIn("PRIVATE", str(preview))
                with self.assertRaises(UserError):
                    store.add_json(raw, "bad")
            self.assertEqual(original, store.path.read_bytes())


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self.setup_gateway()

    async def setup_gateway(self):
        tmp = tempfile.TemporaryDirectory(prefix="gateway test ", dir=ROOT)
        self.addCleanup(tmp.cleanup)
        codex = Path(tmp.name) / "config.toml"
        codex.write_text(
            """[mcp_servers.synthetic]
command = "{python}"
args = ["-m", "gateway.demo", "PRIVATE_ARG"]
env = { SECRET = "PRIVATE_ENV" }
[mcp_servers.web]
url = "https://example.test/DO_NOT_SHARE"
""",
            "utf-8",
        )
        self.store = Store(Path(tmp.name) / "servers.json", codex)
        self.store.settings.servers["demo"].enabled = False
        self.store.settings.servers["second"] = self.store.settings.servers["demo"].model_copy(deep=True)
        # Simulate an existing installation without shipping a personal server path.
        self.store.settings.servers["superstar_checker"] = self.store.settings.servers["demo"].model_copy(
            update={"public_id": "xxt", "allowed_tools": ["get_courses"]}
        )
        self.hub = Hub(self.store, BASE)
        socks = [bind(0) for _ in range(3)]
        self.local, self.panel, self.edge = [f"http://127.0.0.1:{s.getsockname()[1]}" for s in socks]
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, socks, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        # Browser steps can idle the separate test client across the server's
        # five-second keep-alive boundary. Retire its connection first.
        self.client = httpx.AsyncClient(timeout=40, trust_env=False, limits=httpx.Limits(keepalive_expiry=2))
        self.host = {"Host": urlsplit(BASE).netloc}
        self.key = self.hub.backends["demo"].local_token

    async def asyncTearDown(self):
        await self.client.aclose()
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 20)

    async def api(self, op, sid="demo", status=200, **params):
        r = await self.client.post(
            f"{self.panel}/api/{op}", json={"id": sid, **params}, headers=headers(self.hub.admin_token)
        )
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def rpc(self, method="tools/list", params=None, *, key=None, sid="demo", public=False, status=200):
        url = (self.edge if public else self.local) + "/mcp/" + sid
        h = headers(self.key if key is None else key)
        if key == "":
            del h["Authorization"]
        if public:
            h.update(self.host)
        r = await self.client.post(
            url, headers=h, json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
        )
        self.assertEqual(r.status_code, status, r.text)
        if status == 200:
            return r.json()["result"]
        return r

    async def start_stdio_probe(self):
        backend = self.hub.backends['demo']
        work = self.store.path.parent
        backend.spec.args = ['-I', '-B', str(ROOT / 'tests/fixtures/stdio_probe.py')]
        backend.spec.cwd = str(work)
        backend.spec.allowed_tools = ['echo']
        await self.api('start')
        return backend, work

    async def test_stdio_stop_interrupts_http_without_losing_response(self):
        async with asyncio.timeout(15):
            backend, work = await self.start_stdio_probe()
            call = asyncio.create_task(self.rpc('tools/call', {'name': 'echo', 'arguments': {'mode': 'hold'}}))
            try:
                while 'echo' not in (work / 'events').read_text().splitlines():
                    await asyncio.sleep(.01)
                await self.api('stop')
                self.assertEqual(backend.state, 'stopped')
                result = await asyncio.wait_for(call, 2)
                self.assertTrue(result['isError'])
                self.assertNotIn('structuredContent', result)
            finally:
                (work / 'release').touch()
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

    async def test_stdio_ping_failure_drains_an_accepted_tool_request(self):
        ping, fail = asyncio.Event(), asyncio.Event()

        async def delayed_failure(session):
            ping.set()
            await fail.wait()
            raise ConnectionError('PRIVATE_PING')

        with patch('gateway.runtime.PING_INTERVAL', .02), patch('gateway.stdio.StdioSession.send_ping', delayed_failure):
            async with asyncio.timeout(15):
                backend, work = await self.start_stdio_probe()
                await asyncio.wait_for(ping.wait(), 3)
                call = asyncio.create_task(self.rpc('tools/call', {'name': 'echo', 'arguments': {'mode': 'hold'}}))
                try:
                    while 'echo' not in (work / 'events').read_text().splitlines():
                        await asyncio.sleep(.01)
                    fail.set()
                    result = await asyncio.wait_for(call, 3)
                    self.assertTrue(result['isError'])
                    self.assertEqual(result['content'][0]['text'], '调用中断，请检查服务状态。')
                    await asyncio.wait_for(asyncio.shield(backend.task), 6)
                    self.assertEqual(backend.state, 'error')
                    self.assertNotIn('PRIVATE_PING', backend.error)
                finally:
                    fail.set()
                    (work / 'release').touch()
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)

    async def test_stdio_crash_returns_mcp_error_before_disconnect(self):
        async with asyncio.timeout(15):
            backend, work = await self.start_stdio_probe()
            failed = await self.rpc('tools/call', {'name': 'echo', 'arguments': {'mode': 'crash'}})
            self.assertTrue(failed['isError'])
            self.assertEqual(failed['content'][0]['text'], '调用中断，请检查服务状态。')
            await asyncio.wait_for(backend.task, 5)
            self.assertEqual(backend.state, 'error')
            await self.rpc(status=401)
            await self.api('restart')
            self.assertEqual((work / 'events').read_text().splitlines().count('echo'), 1)
            result = await self.rpc('tools/call', {'name': 'echo', 'arguments': {'ok': 1}})
            self.assertEqual(result['structuredContent']['arguments'], {'ok': 1})

    async def test_official_http_client_and_cursor(self):
        await self.api("start")
        async with (
            httpx.AsyncClient(headers=headers(self.key), trust_env=False) as client,
            streamable_http_client(self.local + RESOURCE, http_client=client) as streams,
            ClientSession(*streams[:2]) as session,
        ):
            init = await session.initialize()
            self.assertEqual(init.serverInfo.name, "demo")
            self.assertEqual(
                [t.name for t in (await session.list_tools()).tools],
                ["get_courses", "get_todos"],
            )
            called = await session.call_tool("get_todos", {})
            self.assertFalse(called.isError, str(called.content))
            first = called.structuredContent
            self.assertFalse(first["complete"])
        params = {"name": "get_todos", "arguments": {"cursor": first["next"]}}
        result = await self.rpc("tools/call", params)
        self.assertTrue(result["structuredContent"]["complete"])
        self.assertEqual(result["structuredContent"]["items"], ["观察叶片"])
        await self.api("restart")
        result = await self.rpc("tools/call", params)
        self.assertTrue(result["isError"])
        self.assertIn("重新查询", result["content"][0]["text"])
        await self.api("stop")
        await self.rpc(status=401)

    async def test_per_service_allowlist_and_redaction(self):
        await asyncio.gather(self.api("start"), self.api("start", "second"))
        for key in ["", "bad"]:
            await self.rpc(key=key, status=401)
        await self.rpc(sid="second", status=401)
        await self.rpc(public=True, status=404)
        for name in ["echo", "missing"]:
            result = await self.rpc("tools/call", {"name": name, "arguments": {}})
            self.assertTrue(result["isError"])
        await self.api("tools", allowed=["echo"])
        self.assertEqual([t["name"] for t in (await self.rpc())["tools"]], ["echo"])
        self.assertEqual(Store(self.store.path).settings.servers["demo"].allowed_tools, ["echo"])
        args = {"name": "echo", "arguments": {"text": "PRIVATE_QUESTION"}}
        self.assertEqual(
            (await self.rpc("tools/call", args))["structuredContent"]["text"], "PRIVATE_QUESTION"
        )
        await self.api("tools", allowed=[])
        self.assertTrue((await self.rpc("tools/call", args))["isError"])
        await self.api("tools", allowed=["missing"], status=409)
        await self.api("rotate")
        await self.rpc(status=401)
        state = json.dumps(await self.api("state"))
        for private in [self.key, self.hub.admin_token, "PRIVATE_QUESTION", self.local + RESOURCE]:
            self.assertNotIn(private, state)

    async def test_mcp_call_history_is_per_service_and_panel_only(self):
        await asyncio.gather(self.api('start'), self.api('start', 'second'))
        await self.api('probe')
        await self.rpc('tools/call', {'name': 'echo', 'arguments': {'text': 'PRIVATE_REJECTED'}})
        self.assertEqual((await self.api('call-list'))['rows'], [])
        await self.api('tools', allowed=['echo', 'get_todos'])
        for name, args in [('echo', {'text': 'PRIVATE_QUESTION'}), ('get_todos', {'cursor': 'PRIVATE_CURSOR'})]:
            await self.rpc('tools/call', {'name': name, 'arguments': args})
        history = await self.api('call-list')
        self.assertEqual((await self.api('call-list', 'second'))['rows'], [])
        self.assertEqual([(r['name'], r['status'], r['source']) for r in history['rows']],
                         [('get_todos', 'error', 'local'), ('echo', 'completed', 'local')])
        state = await self.api('state')
        service = next(s for s in state['servers'] if s['id'] == 'demo')
        self.assertEqual((service['call_count'], service['call_revision']), (2, history['revision']))
        self.assertNotIn(history['rows'][0]['id'], str(state))
        for value in ['PRIVATE_', self.hub.admin_token, self.key]:
            self.assertNotIn(value, str(history) + str(state))
        for op in ('call-list', 'call-clear'):
            data = {'id': 'demo', 'revision': history['revision']}
            r = await self.client.post(self.panel + '/api/' + op, json=data, headers=headers(self.key))
            self.assertEqual(r.status_code, 401)
            for base, host in [(self.local, {}), (self.edge, self.host)]:
                r = await self.client.post(base + '/api/' + op, json=data,
                                           headers={**headers(self.hub.admin_token), **host})
                self.assertNotEqual(r.status_code, 200)
                self.assertNotIn(history['rows'][0]['id'], r.text)
        self.assertEqual(history, await self.api('call-list'))
        await self.api('restart')
        self.assertEqual((await self.api('call-list'))['rows'], [])
        await self.api('call-clear', status=409, revision=history['revision'])

    async def test_release_branding_and_local_icon(self):
        self.assertEqual(SERVER_VERSION, "1.8.0")
        self.assertEqual((await self.api("state"))["version"], SERVER_VERSION)
        index = await self.client.get(self.panel + "/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("<title>DeskPier · 本机控制台</title>", index.text)
        self.assertIn('<link rel="icon" href="/gateway.ico" type="image/x-icon" />', index.text)
        self.assertIn('id="overview-pane"', index.text)
        self.assertNotIn(">Gemini MCP Gateway<", index.text)
        overview = await self.client.get(self.panel + "/overview.js")
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.headers["Content-Security-Policy"], index.headers["Content-Security-Policy"])

        icon = await self.client.get(self.panel + "/gateway.ico")
        self.assertEqual(icon.status_code, 200)
        self.assertEqual(icon.content, (ROOT / "gateway" / "static" / "gateway.ico").read_bytes())
        self.assertEqual(icon.headers["Content-Type"], "image/x-icon")
        self.assertEqual(icon.headers["Content-Security-Policy"], index.headers["Content-Security-Policy"])
        self.assertIn("img-src 'self' data:", icon.headers["Content-Security-Policy"])
        for url in (self.local, self.edge):
            response = await self.client.get(
                url + "/gateway.ico", headers=self.host if url == self.edge else {}
            )
            self.assertEqual(response.status_code, 404)

        tray = (ROOT / "gateway" / "tray.py").read_text("utf-8")
        self.assertIn('"DeskPier"', tray)
        self.assertNotIn('DeskPier Preview', tray)
        self.assertIn('"GeminiMCPGatewayTray"', tray)

    async def test_panel_isolation_and_import(self):
        for url in [self.local, self.edge]:
            r = await self.client.post(
                url + "/api/state",
                headers={**headers(self.hub.admin_token), **(self.host if url == self.edge else {})},
                json={},
            )
            self.assertEqual(r.status_code, 404)
        for h, status in [
            ({}, 401),
            ({"Host": "bad.host"}, 403),
            ({"Origin": "https://other.example"}, 403),
            ({"X-Forwarded-For": "1.2.3.4"}, 403),
        ]:
            r = await self.client.post(self.panel + "/api/state", headers=h, json={})
            self.assertEqual(r.status_code, status)
        t = (await self.api("ticket"))["value"]
        for expected in (200, 401):
            r = await self.client.post(self.panel + "/api/redeem", headers=headers(t), json={})
            self.assertEqual(r.status_code, expected)
        before = self.store.codex.read_bytes()
        preview = await self.api("preview")
        self.assertTrue(preview["items"][1]["reason"])
        item = preview["items"][0]
        await self.api("import", key=item["key"], fingerprint=item["fingerprint"])
        for s in ["PRIVATE_ARG", "PRIVATE_ENV", "DO_NOT_SHARE"]:
            self.assertNotIn(s, str(preview) + self.store.path.read_text("utf-8"))
        self.assertEqual(before, self.store.codex.read_bytes())
        self.assertEqual(self.hub.backends["synthetic"].state, "stopped")
        await self.api("start", "synthetic")
        await self.api("stop", "synthetic")
        self.store.codex.write_bytes(before.replace(b"PRIVATE_ARG", b"new_value"))
        await self.api("start", "synthetic", status=409)
        await self.api("remove", "synthetic")
        self.assertNotIn("synthetic", self.hub.backends)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    async def test_json_import_lifecycle(self):
        sid = "new-demo"
        launch = {
            "command": "{python}",
            "args": ["-m", "gateway.demo", "PRIVATE_ARG"],
            "env": {"PRIVATE_KEY": "PRIVATE_VALUE"},
            "cwd": str(ROOT),
            "type": "stdio",
        }
        raw = json.dumps(
            {"mcpServers": {sid: launch, "web": {"url": "PRIVATE_URL"}, "demo": launch, "xxt": launch}}
        )
        for op in ("import-json", "preview-json"):
            r = await self.client.post(self.panel + "/api/" + op, json={"text": raw, "key": sid})
            self.assertEqual(r.status_code, 401)
        preview = (await self.api("preview-json", text=raw))["items"]
        self.assertEqual(preview[0], {"key": sid, "reason": "", "args": 3, "env": 1})
        self.assertTrue(all(row["reason"] for row in preview[1:]))
        for key in ["demo", "web", "xxt", "missing"]:
            await self.api("import-json", text=raw, key=key, status=409)
        self.assertEqual((await self.api("import-json", text=raw, key=sid))["id"], sid)
        await self.api("import-json", text=raw, key=sid, status=409)
        backend = self.hub.backends[sid]
        info = backend.info()
        self.assertEqual(info["origin"], "json")
        self.assertEqual(info["state"], "stopped")
        self.assertFalse(info["public"] or info["enabled"] or info["allowed"])
        disk = json.loads(self.store.path.read_text("utf-8"))["servers"][sid]
        self.assertEqual(set(disk), {"title", "sealed", "adapter"})
        self.assertNotIn("PRIVATE", str(disk) + str(preview) + str(await self.api("state")))
        restored = Store(self.store.path)
        params = restored.params(restored.settings.servers[sid])
        self.assertEqual(params.args, launch["args"])
        self.assertEqual(params.env, launch["env"])
        await self.api("start", sid)
        self.assertEqual((await self.api("probe", sid))["count"], 0)
        await self.api("remove", sid, status=409)
        call = {"name": "echo", "arguments": {"text": "hello"}}

        async def echo():
            return await self.rpc("tools/call", call, key=backend.local_token, sid=sid)

        self.assertTrue((await echo())["isError"])
        await self.api("tools", sid, allowed=["echo"])
        self.assertEqual((await echo())["structuredContent"], {"text": "hello"})
        await self.api("public", sid, confirm=["echo"])
        await self.api("tools", sid, allowed=[])
        self.assertIsNone(backend.grant)
        self.assertTrue((await echo())["isError"])
        await self.api("restart", sid)
        self.assertEqual((await self.api("probe", sid))["count"], 0)
        await self.api("stop", sid)
        await self.api("remove", sid)
        self.assertNotIn(sid, Store(self.store.path).settings.servers)

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "Windows + Node.js")
    async def test_node_standard_adapter_keeps_results_and_errors(self):
        sid = "superstar_checker"
        del self.hub.backends[sid]
        del self.store.settings.servers[sid]
        raw = json.dumps(
            {
                "mcpServers": {
                    sid: {"command": "node", "args": [str(ROOT / "tests" / "fixtures" / "independent.cjs")]}
                }
            }
        )
        await self.api("import-json", text=raw, key=sid)
        await self.api("start", sid)
        await self.api("tools", sid, allowed=["get_courses"])
        await self.api("public", sid, confirm=["get_courses"])
        await self.api("course-link", sid, confirm=["get_courses"], status=409)
        b = self.hub.backends[sid]
        self.assertFalse(b.course_link_available())
        token = b.grant.issue("test-client").access_token
        params = {"name": "get_courses", "arguments": {}}
        data = await self.rpc("tools/call", params, sid=sid, key=token, public=True)
        self.assertEqual(len(data["content"]), 2)
        params["arguments"] = {"cursor": "test"}
        error = await self.rpc("tools/call", params, sid=sid, key=token, public=True)
        self.assertEqual(error["content"][0]["text"], "original error")

    @unittest.skipUnless(os.name == "nt" and os.getenv("GATEWAY_EDGE_TEST") == "1", "Windows + Edge")
    async def test_edge_mobile_json(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 740})
            page.set_default_timeout(10000)
            await page.goto(self.panel + "/#" + ticket)
            root = page.locator("#overview-pane")
            await expect(root.get_by_role("heading", name="连接总览")).to_be_visible()
            await root.get_by_role("button", name="添加服务").click()
            await root.get_by_role("button", name="粘贴 JSON").click()
            field = page.locator("#json-text")
            await field.fill("PRIVATE_INVALID")
            await page.locator("[data-op=preview-json]").click()
            await expect(page.locator("#json-error")).to_be_visible()
            await expect(field).to_have_value("PRIVATE_INVALID")
            await page.keyboard.press("Escape")
            await expect(field).to_have_count(0)
            await root.get_by_role("button", name="添加服务").click()
            await root.get_by_role("button", name="粘贴 JSON").click()
            await page.locator("#sample").click()
            value = json.loads(await field.input_value())
            value["mcpServers"]["my-demo"]["env"] = {"SECRET": "PRIVATE_TEST"}
            await field.fill(json.dumps(value))
            await page.locator("[data-op=preview-json]").click()
            await expect(page.locator("#json-list")).to_contain_text("my-demo")
            self.assertNotIn("PRIVATE_", await page.content())
            self.assertNotIn(
                "PRIVATE_", await page.evaluate("JSON.stringify([sessionStorage,localStorage,location.href])")
            )
            self.assertTrue(
                await page.evaluate(
                    'document.querySelector("dialog").scrollWidth <= document.querySelector("dialog").clientWidth'
                )
            )
            await page.locator("[data-op=import-json]").click()
            await expect(field).to_have_count(0)
            row = root.locator('article[data-sid="my-demo"]')
            await expect(row).to_be_visible()
            await expect(row.locator("button.row")).to_have_attribute("aria-expanded", "true")
            await row.get_by_role("button", name="启动服务").click()
            await page.locator("#confirm").click()
            await expect(row.locator(".status")).to_have_text("运行中")
            await page.locator("#local-tools > summary").click()
            mode = page.locator("#local-tools").get_by_role("switch", name="学习通模式")
            await expect(mode).not_to_be_checked()
            await mode.click()
            await page.locator("#confirm").click()
            await expect(mode).to_be_checked()
            await row.get_by_role("button", name="工具权限", exact=True).click()
            editor = row.locator(".permission-editor")
            await expect(editor).to_contain_text("已启用 0 / 3")
            await editor.get_by_role("switch", name="启用工具 echo").click()
            await editor.get_by_role("button", name="确认修改").click()
            await expect(editor.get_by_role("switch", name="关闭工具 echo")).to_be_checked()
            self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            await row.get_by_role("button", name="停止", exact=True).click()
            await expect(row.locator(".status")).to_have_text("已停止")
            remove_btn = page.locator("#local-tools [data-op=remove]")
            if not await remove_btn.is_visible():
                await page.locator("#local-tools > summary").click()
            await remove_btn.click()
            await page.locator("#confirm").click()
            await expect(root.locator('article[data-sid="my-demo"]')).to_have_count(0)
            await browser.close()

    async def test_import_adapter_is_opt_in_and_private_only(self):
        entry = next(i for i in (await self.api("preview"))["items"] if i["key"] == "synthetic")
        sid = (await self.api("import", key=entry["key"], fingerprint=entry["fingerprint"]))["id"]
        b = self.hub.backends[sid]
        await self.api("adapter", sid, adapter="xuexitong", status=409)
        await self.api("start", sid)
        self.assertEqual(b.spec.adapter, "standard")
        self.assertTrue(b.info()["adapter_editable"])
        await self.api("adapter", sid, adapter="unknown", status=409)
        with patch.object(self.store, "save", side_effect=OSError):
            await self.api("adapter", sid, adapter="xuexitong", status=400)
        self.assertEqual(b.spec.adapter, "standard")
        await self.api("adapter", sid, adapter="xuexitong")
        self.assertEqual(Store(self.store.path).settings.servers[sid].adapter, "xuexitong")
        self.assertFalse(b.allowed())
        self.assertFalse(b.grant)
        await self.api("tools", sid, allowed=["get_courses"])
        await self.api("public", sid, confirm=["get_courses"])
        self.assertTrue(b.course_link_available())
        self.assertFalse(b.info()["adapter_editable"])
        await self.api("adapter", sid, adapter="standard", status=409)
        await self.api("private", sid)
        await self.api("adapter", sid, adapter="standard")
        self.assertEqual(b.spec.adapter, "standard")
        self.assertEqual(b.allowed(), ["get_courses"])
        await self.api("start")
        await self.api("adapter", adapter="xuexitong", status=409)

    async def test_network_refresh_and_reuse_existing_funnel(self):
        self.hub.tunnel = Tunnel(self.hub)
        self.hub.base = None
        await self.api("start")
        args = {"confirm": ["get_courses", "get_todos"], "base": BASE, "others": []}
        with (
            patch("gateway.tunnel.funnel.public_base", return_value=BASE),
            patch("gateway.tunnel.Foreground") as child,
        ):
            self.assertEqual((await self.api("network"))["base"], BASE)
            with patch("gateway.tunnel.inspect_route", return_value=True) as inspect:
                await self.api("connect", status=409, **{**args, "base": "https://other.test"})
                await self.api("connect", status=409, **{**args, "confirm": ["echo"]})
                inspect.assert_not_called()
                await self.api("connect", **args)
                self.assertEqual((await self.api("state"))["tunnel"]["mode"], "external")
                await self.api("private")
                self.assertEqual(self.hub.tunnel.mode, "idle")
                await self.api("connect", **args)
                with patch("gateway.tunnel.funnel.public_base", return_value=None):
                    await self.api("network")
                self.assertIsNone(self.hub.backends["demo"].grant)
            child.assert_not_called()

    async def test_managed_funnel_last_route_and_revoke(self):
        self.hub.tunnel = Tunnel(self.hub)
        await asyncio.gather(self.api("start"), self.api("start", "second"))
        args = {"confirm": ["get_courses", "get_todos"], "base": BASE, "others": []}
        with (
            patch("gateway.tunnel.inspect_route", side_effect=[False, True, True]),
            patch("gateway.tunnel.Foreground") as child,
        ):
            await self.api("connect", **args)
            self.assertEqual(self.hub.tunnel.mode, "managed")
            await self.api("connect", "second", status=409, **args)
            await self.api("connect", "second", **{**args, "others": ["demo"]})
            child.assert_called_once_with()
            await self.api("private")
            child.return_value.close.assert_not_called()
            self.assertIsNotNone(self.hub.backends["second"].grant)
            await self.api("tools", "second", allowed=[])
            child.return_value.close.assert_called_once_with()
            self.assertEqual(self.hub.tunnel.mode, "idle")
            self.assertEqual((await self.api("probe"))["count"], 2)

    async def test_funnel_crash_failure_and_abort(self):
        self.hub.tunnel = Tunnel(self.hub)
        await self.api("start")
        args = {"confirm": ["get_courses", "get_todos"], "base": BASE, "others": []}
        with (
            patch("gateway.tunnel.inspect_route", return_value=False),
            patch("gateway.tunnel.Foreground") as child,
        ):
            child.return_value.alive.return_value = False
            await self.api("connect", status=409, **args)
            self.assertIsNone(self.hub.backends["demo"].grant)
            self.assertEqual(child.return_value.close.call_count, 1)
            child.return_value.alive.return_value = True
            request = asyncio.create_task(self.api("connect", status=409, **args))
            async with asyncio.timeout(3):
                while self.hub.tunnel.mode != "starting":
                    await asyncio.sleep(0.01)
            await self.api("disconnect-all")
            await request
            self.assertEqual(child.return_value.close.call_count, 2)
            self.assertIsNone(self.hub.backends["demo"].grant)
            with patch("gateway.tunnel.inspect_route", side_effect=[False, True]):
                await self.api("connect", **args)
                child.return_value.alive.return_value = False
                await asyncio.wait_for(self.hub.tunnel.watch, 3)
                self.assertIsNone(self.hub.backends["demo"].grant)
                self.assertIn("断开", self.hub.tunnel.error)
                self.assertEqual(child.return_value.close.call_count, 3)

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_wizard_and_connect(self):
        from playwright.async_api import async_playwright, expect

        self.hub.tunnel = Tunnel(self.hub)
        self.hub.base = None
        self.hub.backends = {"demo": self.hub.backends["demo"]}
        await self.api("start")
        ticket = (await self.api("ticket"))["value"]
        with (
            patch("gateway.tunnel.funnel.public_base", return_value=BASE),
            patch("gateway.tunnel.inspect_route", side_effect=[False, True]),
            patch("gateway.tunnel.Foreground") as child,
        ):
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(channel="msedge", headless=True)
                page = await browser.new_page(viewport={"width": 375, "height": 800})
                page.set_default_timeout(8500)
                await page.goto(self.panel + "/#" + ticket)
                root = page.locator("#overview-pane")
                await expect(page).to_have_title("DeskPier · 本机控制台")
                await expect(root.get_by_role("heading", name="连接总览")).to_be_visible()
                await expect(root.locator(".brand")).to_contain_text("DeskPier")
                await expect(root.locator(".brand img")).to_have_attribute("src", "/gateway.ico")
                wizard = page.locator("#welcome .first-run")
                await expect(wizard).to_be_visible()
                await expect(wizard).to_contain_text("无需登录或开启公网")
                original_allowed = list(self.store.settings.servers["demo"].allowed_tools)
                demo_row = root.locator('article[data-sid="demo"]')

                await self.api("stop")
                await expect(page.locator("[data-op=first-probe]")).to_be_disabled()
                await expect(page.locator("[data-op=first-probe]")).to_contain_text("启动服务后检测")
                await demo_row.get_by_role("button", name="启动服务").click()
                probe = page.locator("[data-op=first-probe]")
                await expect(probe).to_be_enabled()

                async def reject_probe(route):
                    await route.fulfill(
                        status=409, content_type="application/json", body='{"error":"模拟检测失败"}'
                    )

                await page.route("**/api/probe", reject_probe)
                await probe.click()
                await expect(page.locator("#toast")).to_contain_text("模拟检测失败")
                await expect(probe).to_be_enabled()
                await expect(root.locator("main")).to_have_attribute("aria-busy", "false")
                await page.unroute("**/api/probe", reject_probe)
                await probe.click()
                await expect(wizard).to_contain_text("测试通过")
                await expect(wizard).to_contain_text("本机可见 2 个工具")
                await expect(wizard).to_contain_text("文件夹默认只读。导入的 MCP 服务需要手动启动。")
                await expect(wizard).to_contain_text("手动开启公网")

                for op, title, guidance in (
                    ("first-folder", "添加本地目录", "添加后默认只读，公网访问关闭"),
                    ("add-first", "粘贴 MCP 配置", "预览服务"),
                    ("first-codex", "从 Codex 导入", "程序不会自动启动"),
                ):
                    button = wizard.locator(f"[data-op={op}]")
                    await expect(button).to_be_visible()
                    await button.click()
                    await expect(page.locator("#modal-title")).to_have_text(title)
                    await expect(page.locator("#content")).to_contain_text(guidance)
                    self.assertEqual(list(self.hub.backends), ["demo"])
                    self.assertIsNone(self.hub.backends["demo"].grant)
                    self.assertEqual(self.store.settings.servers["demo"].allowed_tools, original_allowed)
                    await page.keyboard.press("Escape")
                    await expect(page.locator("#dialog")).to_be_hidden()

                await page.locator("[data-op=dismiss]").click()
                await expect(wizard).to_have_count(0)
                await root.get_by_role("button", name="接入指南").click()
                await page.locator("[data-op=resume-first]").click()
                await expect(wizard).to_be_visible()
                await expect(wizard).to_contain_text("本机可见 2 个工具")
                for width in (320, 375, 1280):
                    await page.set_viewport_size({"width": width, "height": 800})
                    await expect(wizard).to_be_visible()
                    self.assertTrue(
                        await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
                    )
                await expect(root.locator(".foot")).to_contain_text("v1.8.0")
                self.assertEqual(list(self.hub.backends), ["demo"])
                self.assertIsNone(self.hub.backends["demo"].grant)
                self.assertEqual(self.store.settings.servers["demo"].allowed_tools, original_allowed)
                await demo_row.locator("button.row").click()
                await expect(demo_row.locator("button.row")).to_have_attribute("aria-expanded", "true")

                await self.api("tools", allowed=["get_courses"])
                await expect(demo_row.locator(".dp-svc-fold-count").first).to_have_text("1 / 3 已启用")
                await expect(wizard).to_contain_text("开始检测")
                await expect(wizard).not_to_contain_text("本机可见")
                await probe.click()
                await expect(wizard).to_contain_text("本机可见 1 个工具")
                await expect(wizard).not_to_contain_text("本机可见 2 个工具")

                await page.route("**/api/probe", reject_probe)
                async with page.expect_response("**/api/probe") as failed_probe:
                    await demo_row.get_by_role("button", name="测试连接").click()
                self.assertEqual((await failed_probe.value).status, 409)
                await expect(wizard).to_contain_text("开始检测")
                await expect(wizard).not_to_contain_text("本机可见 1 个工具")
                await page.unroute("**/api/probe", reject_probe)
                await probe.click()
                await expect(wizard).to_contain_text("本机可见 1 个工具")

                await self.api("stop")
                await expect(wizard).not_to_contain_text("测试通过")
                await expect(wizard).not_to_contain_text("本机可见 1 个工具")
                await expect(probe).to_be_disabled()
                await expect(probe).to_contain_text("启动服务后检测")
                await demo_row.get_by_role("button", name="启动服务").click()
                await expect(probe).to_be_enabled()
                await probe.click()
                await expect(wizard).to_contain_text("本机可见 1 个工具")
                await self.api("tools", allowed=original_allowed)
                await expect(wizard).to_contain_text("开始检测")
                await probe.click()
                await expect(wizard).to_contain_text("本机可见 2 个工具")

                await page.set_viewport_size({"width": 375, "height": 800})
                await page.locator("[data-op=dismiss]").click()
                await page.reload()
                await expect(root.get_by_role("heading", name="连接总览")).to_be_visible()
                await expect(page.locator("#welcome .first-run")).to_have_count(0)
                redetect = root.get_by_role("button", name="重新检测")
                await expect(redetect).to_be_visible()
                await redetect.click()
                await demo_row.locator("button.row").click()
                await demo_row.get_by_role("button", name="开启公网访问").click()
                await expect(page.locator("dialog")).to_contain_text(BASE)
                child.assert_not_called()
                await page.locator("#confirm").click()
                await expect(demo_row.locator(".remote")).to_contain_text("待接入")
                await expect(page.locator("#service-sections .gemini-link")).to_be_visible()
                self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                await root.get_by_role("button", name="关闭全部公网").click()
                await page.locator("#confirm").click()
                await expect(demo_row.locator(".remote")).to_contain_text("未开放")
                await expect(demo_row.get_by_role("button", name="开启公网访问")).to_be_visible()
                child.return_value.close.assert_called_once_with()

                async def legacy_state(route):
                    response = await route.fetch()
                    data = await response.json()
                    data["version"] = "1.6.0"
                    await route.fulfill(response=response, body=json.dumps(data))

                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.route("**/api/state", legacy_state)
                await page.reload()
                await expect(root.locator(".foot")).to_contain_text("v1.6.0")
                await expect(root.locator(".foot")).not_to_contain_text("Preview")
                await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_reload_during_slow_refresh_reauthenticates(self):
        from playwright.async_api import async_playwright, expect

        self.hub.tunnel = Tunnel(self.hub)
        self.hub.base = None
        self.hub.backends = {"demo": self.hub.backends["demo"]}
        await self.api("start")
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 800})
            page.set_default_timeout(7000)
            await page.goto(self.panel + "/#" + ticket)
            root = page.locator("#overview-pane")
            await expect(page.locator("#welcome .first-run")).to_be_visible()
            await expect(root.locator("main")).to_have_attribute("aria-busy", "false")
            before = await page.evaluate("sessionStorage.getItem('admin')")
            self.assertTrue(before)
            requested = asyncio.Event()
            state_requests = 0

            async def delayed_state(route):
                nonlocal state_requests
                state_requests += 1
                requested.set()
                await asyncio.sleep(0.18)
                try:
                    await route.continue_()
                except Exception:
                    # The old request is cancelled by navigation; the new page must revalidate.
                    pass

            await page.route("**/api/state", delayed_state)
            await page.locator("[data-op=dismiss]").click()
            await asyncio.wait_for(requested.wait(), 3)
            await page.reload()
            await expect(root.locator(".route")).to_contain_text("本机在线")
            await expect(page.locator("#locked")).to_be_hidden()
            await expect(root).to_be_visible()
            after = await page.evaluate("sessionStorage.getItem('admin')")
            self.assertTrue(after and after == before)
            self.assertGreaterEqual(state_requests, 2)

            await page.evaluate("sessionStorage.setItem('admin', 'invalid-test-token')")
            await page.reload()
            await expect(page.locator("#locked")).to_be_visible()
            await expect(root).to_be_hidden()
            self.assertFalse(await page.evaluate("sessionStorage.getItem('admin')"))

            await page.evaluate("value => sessionStorage.setItem('admin', value)", before)
            await page.reload()
            await expect(root.locator(".route")).to_contain_text("本机在线")
            await page.evaluate("""
                window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}));
                window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
            """)
            self.hub.admin_token = secrets.token_urlsafe(32)
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            await expect(page.locator("#locked")).to_be_visible()
            await expect(root).to_be_hidden()
            self.assertFalse(await page.evaluate("sessionStorage.getItem('admin')"))
            await browser.close()

    async def begin_demo_oauth(self):
        await self.api("start")
        await self.api("public", confirm=["get_courses", "get_todos"])
        c = self.client
        h = self.host
        challenge = await self.rpc(public=True, status=401)
        self.assertIn("resource_metadata", challenge.headers["www-authenticate"])
        prm = (await c.get(self.edge + "/.well-known/oauth-protected-resource" + RESOURCE, headers=h)).json()
        self.assertEqual(prm["resource"], BASE + RESOURCE)
        issuer = self.edge + urlsplit(prm["authorization_servers"][0]).path
        meta = (await c.get(issuer + "/.well-known/oauth-authorization-server", headers=h)).json()
        rfc = (
            await c.get(self.edge + "/.well-known/oauth-authorization-server/oauth/demo", headers=h)
        ).json()
        self.assertEqual(meta, rfc)
        self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])
        for callback, status in [("https://example.test/evil", 400), (CALLBACK, 201)]:
            r = await c.post(
                issuer + "/register",
                headers=h,
                json={"redirect_uris": [callback], "token_endpoint_auth_method": "client_secret_post"},
            )
            self.assertEqual(r.status_code, status, r.text)
        client = r.json()
        verifier = secrets.token_urlsafe(48)
        proof = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        auth = {"client_id": client["client_id"], "redirect_uri": CALLBACK, "resource": BASE + RESOURCE}
        r = await c.get(
            issuer + "/authorize",
            headers=h,
            params=dict(
                auth,
                response_type="code",
                scope="mcp",
                state="roundtrip",
                code_challenge=proof,
                code_challenge_method="S256",
            ),
        )
        self.assertEqual(r.status_code, 302, r.text)
        return r.headers["location"], issuer, auth, client, verifier

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_consent_form(self):
        # Let the browser generate the real headers. Keep the entire flow on loopback,
        # including the simulated Google callback, with no live account or tunnel.
        from playwright.async_api import async_playwright

        url, *_ = await self.begin_demo_oauth()
        consent = url.replace(BASE, self.edge)
        html = await self.client.get(consent, headers=self.host)
        pin = (await self.api("pair"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(service_workers="block")
            page.set_default_timeout(5000)

            async def intercept(route):
                if route.request.url == url and route.request.method == "GET":
                    await route.fulfill(headers=dict(html.headers), body=html.content)
                else:
                    await route.fulfill(status=200, content_type="text/plain", body="intercepted")

            await page.route("**/*", intercept)
            await page.goto(url)
            await page.locator('input[name="pin"]').fill(pin)
            async with page.expect_request(lambda r: r.method == "POST", timeout=5000) as event:
                await page.get_by_role("button", name="同意并连接").click()
            post = await event.value
            self.assertTrue(post.url == url)
            fields = await post.all_headers()
            self.assertNotIn("ticket=", fields.get("referer", ""))
            headers = {k: v for k, v in fields.items() if k in ("origin", "content-type")}
            result = await self.client.post(
                consent, headers={**self.host, **headers}, content=post.post_data_buffer
            )
            await browser.close()
        self.assertEqual(result.status_code, 303, result.text)
        self.assertTrue(result.headers["location"].startswith(CALLBACK + "?"))

    async def test_gemini_oauth_and_revocation(self):
        url, issuer, auth, client, verifier = await self.begin_demo_oauth()
        c, h = self.client, self.host
        consent = url.replace(BASE, self.edge)
        page = await c.get(consent, headers=h)
        self.assertNotIn("get_courses", page.text)
        self.assertIn("2 个工具", page.text)
        self.assertEqual(page.headers["referrer-policy"], "strict-origin")
        pin = (await self.api("pair"))["value"]
        for origin in (None, "null", "https://other.example", "https://gateway.example.ts.net"):
            origin_headers = {"Origin": origin} if origin else {}
            refused = await c.post(consent, headers={**h, **origin_headers}, data={"pin": pin})
            self.assertEqual(refused.status_code, 403)
            self.assertIn("来源", refused.text)
            self.assertNotIn(pin, refused.text)
            self.assertNotIn("location", refused.headers)
        for value, status in [("bad", 403), (pin, 303)]:
            r = await c.post(consent, headers={**h, "Origin": BASE}, data={"pin": value})
            self.assertEqual(r.status_code, status, r.text)
        self.assertEqual(r.headers["referrer-policy"], "no-referrer")
        query = parse_qs(urlsplit(r.headers["location"]).query)
        replay = await c.post(consent, headers={**h, "Origin": BASE}, data={"pin": pin})
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(query["state"], ["roundtrip"])
        token = dict(
            auth,
            grant_type="authorization_code",
            client_secret=client["client_secret"],
            code=query["code"][0],
            code_verifier=verifier,
        )
        for change in [{"code_verifier": "x" * 64}, {"resource": BASE + "/mcp/other"}]:
            r = await c.post(issuer + "/token", headers=h, data={**token, **change})
            self.assertEqual(r.status_code, 400, r.text)
        r = await c.post(issuer + "/token", headers=h, data=token)
        self.assertEqual(r.status_code, 200, r.text)
        first = r.json()
        self.assertEqual((await c.post(issuer + "/token", headers=h, data=token)).status_code, 400)
        await self.rpc(public=True, key=first["access_token"])
        await self.rpc('tools/call', {'name': 'get_courses', 'arguments': {}},
                       public=True, key=first['access_token'])
        calls = (await self.api('call-list'))['rows']
        self.assertEqual([(r['name'], r['source']) for r in calls], [('get_courses', 'oauth')])
        self.assertNotIn(first['access_token'], str(calls))
        await self.rpc(key=first["access_token"], status=401)
        await self.api("start", "second")
        await self.api("public", "second", confirm=["get_courses", "get_todos"])
        await self.rpc(public=True, sid="second", key=first["access_token"], status=401)
        refresh = {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
        }
        r = await c.post(issuer + "/token", headers=h, data=refresh)
        self.assertEqual(r.status_code, 200, r.text)
        new = r.json()["access_token"]
        await self.rpc(public=True, key=first["access_token"], status=401)
        result = await self.rpc("tools/call", {"name": "get_courses", "arguments": {}}, public=True, key=new)
        self.assertTrue(result["structuredContent"]["demo"])
        self.assertEqual((await c.post(issuer + "/token", headers=h, data=refresh)).status_code, 400)
        await self.api("private")
        await self.rpc(public=True, key=new, status=404)
        await self.rpc(public=True, sid="second", key=new, status=401)
        await self.rpc()
        await self.api("public", confirm=["get_courses", "get_todos"])
        await self.rpc(public=True, key=new, status=401)
        await self.api("tools", allowed=["get_courses"])
        self.assertFalse(self.hub.backends["demo"].grant)

    async def test_manual_link_without_registration(self):
        await self.api("start")
        await self.api("tools", allowed=["get_courses"])
        await self.api("manual-id", status=409)
        await self.api("public", confirm=["get_courses"])
        c, h = self.client, self.host
        issuer = self.edge + "/oauth/demo"
        # Two challenges around discovery without any DCR POST.
        await self.rpc(public=True, key="", status=401)
        for path in [
            "/.well-known/oauth-protected-resource/mcp/demo",
            "/oauth/demo/.well-known/oauth-authorization-server",
        ]:
            self.assertEqual((await c.get(self.edge + path, headers=h)).status_code, 200)
        await self.rpc(public=True, key="stale-token", status=401)
        await self.api("manual-secret", status=409)
        cid = (await self.api("manual-id"))["value"]
        self.assertTrue(cid == (await self.api("manual-id"))["value"])
        await self.api("manual-secret", client_id="stale", status=409)
        secret = (await self.api("manual-secret", client_id=cid))["value"]
        self.assertTrue(secret != self.key and secret != self.hub.admin_token)
        await self.rpc(public=True, key=secret, status=401)
        verifier = secrets.token_urlsafe(48)
        proof = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        auth = {
            "client_id": cid,
            "response_type": "code",
            "scope": "mcp",
            "state": "pairing",
            "code_challenge_method": "S256",
            "code_challenge": proof,
            "resource": BASE + RESOURCE,
        }
        for uri in [None, "https://example.test/r/test", CALLBACK + "?next=bad", CALLBACK + "#bad"]:
            params = dict(auth, redirect_uri=uri) if uri else auth
            r = await c.get(issuer + "/authorize", params=params, headers=h)
            self.assertEqual(r.status_code, 400)
            self.assertNotIn("location", r.headers)
        auth["redirect_uri"] = CALLBACK
        r = await c.get(issuer + "/authorize", params=auth, headers=h)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["location"].startswith(BASE + "/oauth/demo/consent?"))
        consent = r.headers["location"].replace(BASE, self.edge)
        self.assertEqual((await c.get(consent, headers=h)).status_code, 200)
        origin = {**h, "Origin": BASE}
        self.assertEqual((await c.post(consent, headers=origin, data={"pin": secret})).status_code, 403)
        pin = (await self.api("pair"))["value"]
        r = await c.post(consent, headers=origin, data={"pin": pin})
        self.assertEqual(r.status_code, 303)
        code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
        token = {
            "client_id": cid,
            "grant_type": "authorization_code",
            "redirect_uri": CALLBACK,
            "code": code,
            "code_verifier": verifier,
            "client_secret": secret,
        }
        for change, status in [
            ({"client_secret": "wrong"}, 401),
            ({"code_verifier": "b" * 45}, 400),
            ({"redirect_uri": CALLBACK + "2"}, 400),
            ({"resource": BASE + "/mcp/second"}, 400),
        ]:
            r = await c.post(issuer + "/token", headers=h, data={**token, **change})
            self.assertEqual(r.status_code, status)
        r = await c.post(issuer + "/token", headers=h, data=token)
        self.assertEqual(r.status_code, 200)
        creds = r.json()
        tools = (await self.rpc(public=True, key=creds["access_token"]))["tools"]
        self.assertEqual([t["name"] for t in tools], ["get_courses"])
        refresh = {"grant_type": "refresh_token", "refresh_token": creds["refresh_token"]}
        for password, status in [("wrong", 401), (secret, 200)]:
            r = await c.post(issuer + "/token", headers=h, data=refresh, auth=(cid, password))
            self.assertEqual(r.status_code, status)
        state = await self.api("state")
        self.assertNotIn("客户端注册 201", str(state["logs"]))
        for private in [cid, secret, verifier, code, pin, "stale-token"]:
            self.assertFalse(private in str(state) or private in self.store.path.read_text("utf-8"))
        await self.api("private")
        await self.api("public", confirm=["get_courses"])
        self.assertEqual((await c.get(issuer + "/authorize", params=auth, headers=h)).status_code, 400)
        await self.api("manual-secret", client_id=cid, status=409)

    async def test_manual_expiry_and_route_diagnostics(self):
        from time import time
        from unittest.mock import patch

        await asyncio.gather(self.api("start"), self.api("start", "second"))
        for sid in ["demo", "second"]:
            await self.api("public", sid, confirm=["get_courses", "get_todos"])
        cid = (await self.api("manual-id"))["value"]
        await self.api("manual-secret", "second", client_id=cid, status=409)
        for path, h in [
            ("/oauth/PRIVATE_PATH/register", self.host),
            ("/mcp/PRIVATE_PATH", self.host),
            (RESOURCE, {"Host": "PRIVATE_HOST"}),
        ]:
            r = await self.client.post(self.edge + path + "?ticket=PRIVATE_TICKET", headers=h, json={})
            self.assertEqual(r.status_code, 404)
        await self.rpc(public=True, key="PRIVATE_KEY", status=401)
        logs = str((await self.api("state"))["logs"])
        self.assertNotIn("PRIVATE_", logs)
        for label in ["未匹配授权入口 404（客户端注册）", "未开放 MCP 路由 404", "主机不匹配 404", "无效凭据"]:
            self.assertIn(label, logs)
        with patch("gateway.oauth.time", return_value=time() + 901):
            await self.api("manual-secret", client_id=cid, status=409)
            self.assertIsNone(await self.hub.backends["demo"].grant.get_client(cid))
            self.assertTrue(cid != (await self.api("manual-id"))["value"])

    async def test_public_oauth_probes_are_distinct_and_redacted(self):
        await self.api("start")
        await self.api("public", confirm=["get_courses", "get_todos"])
        url = self.edge + RESOURCE
        for method in ("HEAD", "GET", "OPTIONS"):
            response = await self.client.request(method, url, headers=self.host)
            self.assertEqual(response.status_code, 401)
            self.assertIn("resource_metadata", response.headers["www-authenticate"])
            self.assertIn(method, self.hub.events[0]["event"])
        for method in (
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
            "PRIVATE_RPC",
        ):
            r = await self.rpc(method, {"name": "PRIVATE_NAME"}, key="", public=True, status=401)
            self.assertEqual(r.headers["cache-control"], "no-store")
            self.assertEqual(r.json()["error"], "unauthorized")
            self.assertIn(method if method != "PRIVATE_RPC" else "其他", self.hub.events[0]["event"])
        r = await self.rpc("initialize", key="PRIVATE_TOKEN", public=True, status=401)
        self.assertEqual(r.json()["error"], "invalid_token")
        self.assertIn("无效凭据", self.hub.events[0]["event"])
        self.assertNotIn("PRIVATE_", str(self.hub.events))
        self.assertFalse(any(e["event"].endswith("读取工具清单") for e in self.hub.events))

    async def test_probe_diagnostics_do_not_block_or_echo_untrusted_bodies(self):
        from unittest.mock import patch

        from starlette.requests import Request

        from gateway.http import read_probe

        async def stalled():
            await asyncio.Event().wait()

        scope = {"type": "http", "method": "POST", "headers": [(b"content-type", b"application/json")]}
        for payload in (b'{"method":[]}', b"[]", b'"PRIVATE_BODY"', b"[" * 2000, b"{}" * 9000, b"\xff"):

            async def receive(body=payload):
                return {"type": "http.request", "body": body}

            label, _ = await read_probe(Request(scope, receive))
            self.assertNotIn("PRIVATE", label)
            self.assertNotIn("initialize", label)
        with patch("gateway.http.PROBE_TIMEOUT", 0.05):
            self.assertIn("超时", (await asyncio.wait_for(read_probe(Request(scope, stalled)), 1))[0])

        fragments = iter([b'{"method":"init', b'ialize"}'])

        async def delayed():
            data = next(fragments)
            if data.endswith(b"init"):
                await asyncio.sleep(0.35)
            return {"type": "http.request", "body": data, "more_body": data.endswith(b"init")}

        self.assertEqual((await read_probe(Request(scope, delayed)))[0], "POST initialize")

    async def test_public_handshake_cannot_discover_or_invoke_tools(self):
        await self.api("start")
        await self.api("public", confirm=["get_courses", "get_todos"])
        b = self.hub.backends["demo"]
        params = {
            "protocolVersion": "2025-06-18",
            "clientInfo": {"name": "PRIVATE_CLIENT", "version": "1"},
            "capabilities": {},
        }
        await self.rpc("initialize", params, public=True, key="", status=401)
        b.spec.public_handshake = True
        stream = await self.client.get(self.edge + RESOURCE, headers=self.host)
        self.assertEqual(stream.status_code, 405)
        self.assertEqual(stream.headers["allow"], "POST")
        result = await self.rpc("initialize", params, public=True, key="")
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "demo")
        self.assertNotIn("get_courses", str(result))
        await self.rpc("initialize", params, public=True, key="invalid", status=401)
        await self.rpc("initialize", params, key="", status=401)
        await self.rpc("initialize", {}, public=True, key="", status=401)
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        res = await self.client.post(self.edge + RESOURCE, headers=self.host, json=notification)
        self.assertEqual(res.status_code, 202)
        for method in ("tools/list", "tools/call", "ping"):
            r = await self.rpc(
                method, {"name": "get_courses", "arguments": {}}, key="", public=True, status=401
            )
            self.assertIn("resource_metadata", r.headers["www-authenticate"])
        self.assertNotIn("PRIVATE_CLIENT", str(self.hub.events))
        self.assertFalse(any("工具" in e["event"] for e in self.hub.events))
        await self.api("private")
        await self.rpc("initialize", params, key="", public=True, status=404)

    async def test_public_handshake_keeps_its_identity_after_oauth(self):
        sid = "superstar_checker"
        b = self.hub.backends[sid]
        b.spec = self.store.settings.servers["demo"].model_copy(
            update={"public_id": "xxt", "public_handshake": True, "allowed_tools": ["get_courses"]}
        )
        await self.api("start", sid)
        await self.api("public", sid, confirm=["get_courses"])
        params = {
            "protocolVersion": "2025-11-25",
            "clientInfo": {"name": "PRIVATE_APP", "version": "1"},
            "capabilities": {},
        }
        before = await self.rpc("initialize", params, public=True, sid="xxt", key="")
        token = b.grant.issue("test-client").access_token
        after = await self.rpc("initialize", params, public=True, sid="xxt", key=token)
        self.assertEqual(before, after)
        self.assertEqual(after["serverInfo"]["name"], "xxt")
        local = await self.rpc("initialize", params, sid=sid, key=b.local_token)
        self.assertEqual(local["serverInfo"]["name"], sid)
        await self.rpc("tools/list", public=True, sid="xxt", key="", status=401)
        tools = await self.rpc("tools/list", public=True, sid="xxt", key=token)
        self.assertEqual([t["name"] for t in tools["tools"]], ["get_courses"])
        self.assertNotIn("PRIVATE_APP", str(self.hub.events))

    async def test_gemini_receives_all_course_rows_in_one_text_block(self):
        sid = "superstar_checker"
        b = self.hub.backends[sid]
        b.spec = self.store.settings.servers["demo"].model_copy(
            update={
                "args": [str(ROOT / "tests" / "fixtures" / "course_rows.py")],
                "public_id": "xxt",
                "allowed_tools": ["get_courses"],
            }
        )
        await self.api("start", sid)
        params = {"name": "get_courses", "arguments": {}}
        local = await self.rpc("tools/call", params, sid=sid, key=b.local_token)
        rows = [json.loads(block["text"]) for block in local["content"]]
        self.assertEqual(len(rows), 40)
        self.assertEqual(rows[-1]["class_id"], 139)

        await self.api("public", sid, confirm=["get_courses"])
        link = (await self.api("course-link", sid, confirm=["get_courses"]))["value"]
        url = self.edge + urlsplit(link).path
        h = {**self.host, "Accept": "application/json, text/event-stream"}
        async with (
            httpx.AsyncClient(headers=h, trust_env=False) as client,
            streamable_http_client(url, http_client=client) as streams,
            ClientSession(*streams[:2]) as session,
        ):
            await session.initialize()
            await session.list_tools()
            await self.api("course-approve", sid, nonce=b.grant.course_link.nonce)
            result = await session.call_tool("get_courses", {})
            self.assertFalse(result.isError)
            self.assertEqual(len(result.content), 1)
            # A consumer keeping just the last text block must see every class, in order.
            data = json.loads(result.content[-1].text)
            self.assertEqual(data["courses"], rows)
            self.assertEqual(data["total_records"], 40)
            self.assertEqual(data["unique_course_count"], 38)
            self.assertEqual(data["active_records"], 2)

        key = b.grant.issue("test-client").access_token
        oauth = await self.rpc("tools/call", params, sid="xxt", public=True, key=key)
        self.assertEqual([json.loads(item["text"]) for item in oauth["content"]], [data])
        self.assertNotIn("模拟课程", str(self.hub.events))

    async def test_course_link_requires_local_approval_and_expires(self):
        from unittest.mock import patch

        sid = "superstar_checker"
        b = self.hub.backends[sid]
        b.spec = self.store.settings.servers["demo"].model_copy(
            update={"public_id": "xxt", "allowed_tools": ["get_courses"]}
        )
        await self.api("start", sid)
        await self.api("course-link", sid, status=409)
        await self.api("public", sid, confirm=["get_courses"])
        await self.api("course-link", sid, status=409)
        value = (await self.api("course-link", sid, confirm=["get_courses"]))["value"]
        self.assertTrue(value.startswith(BASE + "/session/"))
        path = urlsplit(value).path
        key = path.split("/")[-1]
        url = self.edge + path
        h = {**self.host, "Accept": "application/json, text/event-stream"}

        async def post(method, params=None, extra=None):
            payload = {"jsonrpc": "2.0", "id": 8, "method": method, "params": params or {}}
            return await self.client.post(url, headers={**h, **(extra or {})}, json=payload)

        async def state():
            info = await self.api("state")
            self.assertNotIn(key, str(info) + self.store.path.read_text("utf8"))
            return next(x["course_link"] for x in info["servers"] if x["id"] == sid)

        async def call(name="get_courses", args=None):
            r = await post("tools/call", {"name": name, "arguments": args or {}})
            return r.json()["result"]

        initial = await state()
        nonce = initial["id"]
        self.assertNotEqual(nonce, key)
        self.assertEqual(initial["progress"], "waiting")
        self.assertNotIn("last_error", initial)
        await self.api("course-approve", sid, nonce=nonce, status=409)
        for bad in (self.edge + "/session/" + "A" * 43, url + "/other", self.edge + "/session/" + nonce):
            self.assertEqual((await self.client.head(bad, headers=h)).status_code, 404)
        self.assertEqual((await self.client.head(url, headers=h)).status_code, 200)
        self.assertEqual((await state())["progress"], "reached")
        self.assertEqual((await self.client.get(url, headers=h)).status_code, 405)
        self.assertNotIn("last_error", await state())
        self.assertEqual((await post("tools/list", extra={"Origin": "https://bad.example"})).status_code, 403)
        self.assertEqual((await state())["last_error"]["status"], 403)
        failed = await state()
        self.assertEqual((await self.client.get(url, headers=h)).status_code, 405)
        self.assertEqual(await state(), failed)
        self.assertEqual((await self.client.head(url, headers=h)).status_code, 200)
        self.assertEqual(await state(), failed)
        self.assertEqual(
            (await post("tools/list", extra={"Authorization": "Bearer invalid"})).status_code, 403
        )
        for suffix in ("", path):
            meta = await self.client.get(
                self.edge + "/.well-known/oauth-protected-resource" + suffix, headers=h
            )
            self.assertEqual(meta.status_code, 404)
        await self.rpc(sid="xxt", public=True, key=key, status=401)
        await self.rpc(sid=sid, key=key, status=401)
        result = await post("tools/list")
        self.assertEqual([t["name"] for t in result.json()["result"]["tools"]], ["get_courses"])
        self.assertIn("no-store", result.headers["cache-control"])
        listed = await state()
        self.assertTrue(listed["seen"])
        self.assertFalse(listed["active"])
        self.assertEqual(listed["progress"], "listed")
        self.assertNotIn("last_error", listed)
        blocked = await call()
        self.assertTrue(blocked["isError"])
        self.assertIn("允许查询 1 小时", blocked["content"][0]["text"])
        self.assertNotIn("工具调用完成", str(self.hub.events))
        await self.api("course-approve", sid, nonce="other", status=409)
        await self.api("course-approve", sid, nonce=nonce)
        active = await state()
        self.assertTrue(active["active"])
        self.assertEqual(active["progress"], "active")
        self.assertNotIn("last_error", active)
        await self.api("course-approve", sid, nonce=nonce, status=409)
        self.assertTrue((await call())["structuredContent"]["demo"])
        self.assertTrue((await call("get_todos"))["isError"])
        self.assertTrue((await call(args={"unexpected": 1}))["isError"])
        calls = (await self.api('call-list', sid))['rows']
        self.assertEqual([(r['name'], r['source']) for r in calls], [('get_courses', 'link')])
        self.assertNotIn(key, str(calls))
        with patch("gateway.course_link.time", return_value=10**11):
            self.assertIsNone(await state())
            self.assertEqual((await post("tools/list")).status_code, 404)
        self.assertIsNone(await state())
        self.assertEqual(
            (
                await self.client.get(self.edge + "/.well-known/oauth-protected-resource", headers=h)
            ).status_code,
            200,
        )
        await self.api("course-link", sid, confirm=["get_courses"])
        await self.api("course-revoke", sid, nonce=nonce, status=409)
        await self.api("course-revoke", sid, nonce=(await state())["id"])
        self.assertIsNone(await state())
        value = (await self.api("course-link", sid, confirm=["get_courses"]))["value"]
        url = self.edge + urlsplit(value).path
        await self.api("tools", sid, allowed=["get_courses", "get_todos"])
        self.assertEqual((await post("tools/list")).status_code, 404)
        await self.api("public", sid, confirm=["get_courses", "get_todos"])
        await self.api("course-link", sid, confirm=["get_courses"], status=409)
        self.assertIsNone(await state())

    async def test_public_id_discovery_and_diagnostics(self):
        sid = "superstar_checker"
        b = self.hub.backends[sid]
        # Use the mock process with a distinct local ID, public path and tool list.
        b.spec = self.store.settings.servers["demo"].model_copy(
            update={"public_id": "xxt", "allowed_tools": ["get_courses"]}
        )
        await self.api("start", sid)
        await self.api("public", sid, confirm=["get_courses"])
        self.assertEqual((await self.api("probe", sid))["count"], 1)
        await self.rpc(sid="xxt", key=b.local_token, status=404)
        await self.rpc(sid=sid, public=True, key="", status=404)
        r = await self.rpc(sid="xxt", public=True, key="", status=401)
        path = "/.well-known/oauth-protected-resource/mcp/xxt"
        self.assertIn(BASE + path, r.headers["www-authenticate"])
        meta = (await self.client.get(self.edge + path, headers=self.host)).json()
        self.assertEqual(meta["resource"], BASE + "/mcp/xxt")
        self.assertEqual(meta["authorization_servers"], [BASE + "/oauth/xxt"])
        issuer = self.edge + "/oauth/xxt"
        for path in [
            "/oauth/xxt/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/oauth/xxt",
            "/.well-known/oauth-authorization-server/mcp/xxt",
            "/mcp/xxt/.well-known/oauth-authorization-server",
        ]:
            m = (await self.client.get(self.edge + path, headers=self.host)).json()
            self.assertEqual(m["issuer"], BASE + "/oauth/xxt")
            self.assertEqual(m["registration_endpoint"], BASE + "/oauth/xxt/register")
        reg = await self.client.post(
            issuer + "/register",
            headers=self.host,
            json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"},
        )
        self.assertEqual(reg.status_code, 201)
        bad = await self.client.get(issuer + "/consent?ticket=PRIVATE_TICKET", headers=self.host)
        self.assertEqual(bad.status_code, 400)
        tok = b.grant.issue(reg.json()["client_id"]).access_token
        tools = await self.rpc(sid="xxt", public=True, key=tok)
        self.assertEqual([t["name"] for t in tools["tools"]], ["get_courses"])
        state = await self.api("state")
        self.assertEqual(next(x for x in state["servers"] if x["id"] == sid)["public_id"], "xxt")
        logs = [l["event"] for l in state["logs"] if l["id"] == sid]
        for part in ["MCP 入口 401", "资源发现 200", "授权发现 200", "客户端注册 201", "配对页面 400"]:
            self.assertTrue(any(event.startswith(part) for event in logs), part)
        for private in [tok, reg.json()["client_id"], "PRIVATE_TICKET", CALLBACK, BASE, b.local_token]:
            self.assertNotIn(private, str(state["logs"]))
        await self.api("private", sid)
        await self.rpc(sid="xxt", public=True, key=tok, status=404)
        self.assertEqual(
            (
                await self.client.get(issuer + "/.well-known/oauth-authorization-server", headers=self.host)
            ).status_code,
            404,
        )

    async def test_public_id_cannot_shadow_another_service(self):
        from gateway.config import Settings

        settings = self.store.settings.model_dump()
        for invalid in ["demo", "bad/path", "", "../bad", "strange?query"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                settings["servers"]["second"]["public_id"] = invalid
                Settings.model_validate(settings)
        settings["servers"]["second"]["public_id"] = "synthetic"
        self.store.settings = Settings.model_validate(settings)
        entry = next(i for i in self.store.preview() if i["key"] == "synthetic")
        self.assertTrue(entry["reason"])
        with self.assertRaises(ValueError):
            settings["servers"]["demo"]["public_id"] = "synthetic"
            Settings.model_validate(settings)

    async def test_switch_public_discovery(self):
        async def metadata(path, status=200):
            response = await self.client.get(self.edge + "/.well-known/" + path, headers=self.host)
            self.assertEqual(response.status_code, status)
            if status == 200:
                return response.json()

        resource = "oauth-protected-resource"
        issuer = "oauth-authorization-server"
        await asyncio.gather(self.api("start"), self.api("start", "second"))
        await self.api("public", confirm=["get_courses", "get_todos"])
        self.assertEqual((await metadata(resource))["resource"], BASE + RESOURCE)
        await self.api("tools", "second", allowed=["get_courses"])
        await self.api("public", "second", confirm=["get_courses"])
        # A host-only request must not silently choose between two services.
        await metadata(resource, 404)
        await metadata(issuer, 404)
        for sid in ["demo", "second"]:
            scoped = await metadata(f"{resource}/mcp/{sid}")
            self.assertEqual(scoped["authorization_servers"], [f"{BASE}/oauth/{sid}"])
        await self.api("private")
        self.assertEqual((await metadata(resource))["resource"], BASE + "/mcp/second")
        self.assertEqual((await metadata(issuer))["issuer"], BASE + "/oauth/second")
        await self.rpc(public=True, status=404)
        await self.rpc(public=True, sid="second", status=401)
        self.assertEqual((await self.api("probe", "second"))["count"], 1)

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_bulk_tools_for_current_service(self):
        from playwright.async_api import async_playwright, expect

        await self.api("start")
        await self.api("tools", allowed=["get_courses"])
        await self.api("public", confirm=["get_courses"])
        ticket = (await self.api("ticket"))["value"]
        all_tools = ["get_courses", "get_todos", "echo"]
        changes = []
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 320, "height": 760})
            page.set_default_timeout(5000)
            page.on("request", lambda r: changes.append(r.post_data_json) if r.url.endswith("/api/tools") else None)
            await page.goto(self.panel + "/#" + ticket)
            root = page.locator("#overview-pane")
            demo_row = root.locator('article[data-sid="demo"]')
            await demo_row.locator("button.row").click()
            await demo_row.get_by_role("button", name="工具权限", exact=True).click()
            editor = demo_row.locator(".permission-editor")
            dialog = editor.get_by_role("dialog")
            enable_all = editor.get_by_role("button", name="全部启用")
            disable_all = editor.get_by_role("button", name="全部关闭")
            await expect(demo_row.locator(".remote")).to_have_text("待接入")
            await expect(editor.get_by_role("note")).to_contain_text("撤销")
            await expect(enable_all).to_be_enabled()
            search = editor.get_by_role("searchbox")
            await search.fill("get_courses")
            await expect(editor.get_by_role("switch")).to_have_count(1)
            await enable_all.click()
            await expect(dialog).to_contain_text("get_todos")
            await expect(dialog).to_contain_text("撤销当前公网授权")
            await dialog.get_by_role("button", name="取消").click()
            await expect(demo_row.locator(".remote")).to_have_text("待接入")
            self.assertFalse(changes)
            self.assertEqual([t["name"] for t in (await self.rpc())["tools"]], ["get_courses"])
            await enable_all.click()
            await dialog.get_by_role("button", name="确认修改").click()
            await expect(enable_all).to_be_disabled()
            await expect(demo_row.locator(".remote")).to_have_text("未开放")
            await expect(search).to_have_value("get_courses")
            self.assertEqual([t["name"] for t in (await self.rpc())["tools"]], all_tools)
            self.assertEqual(len(changes), 1)
            await page.reload()
            await demo_row.locator("button.row").click()
            await demo_row.get_by_role("button", name="工具权限", exact=True).click()
            await expect(enable_all).to_be_disabled()
            await editor.get_by_role("switch", name="关闭工具 get_todos").click()
            await expect(enable_all).to_be_enabled()
            self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            await disable_all.click()
            await expect(editor).to_contain_text("已启用 0 / 3")
            self.assertEqual((await self.rpc())["tools"], [])
            await enable_all.click()
            await dialog.get_by_role("button", name="确认修改").click()
            await expect(enable_all).to_be_disabled()
            await disable_all.click()
            await expect(editor).to_contain_text("已启用 0 / 3")
            self.assertEqual(
                [op["allowed"] for op in changes], [all_tools, ["get_courses", "echo"], [], all_tools, []]
            )
            self.assertEqual(self.store.settings.servers["second"].allowed_tools, ["get_courses", "get_todos"])
            second_row = root.locator('article[data-sid="second"]')
            await second_row.locator("button.row").click()
            await expect(second_row.locator("button.row")).to_have_attribute("aria-expanded", "true")
            await expect(second_row).to_contain_text("服务未运行")
            await second_row.get_by_role("button", name="工具权限", exact=True).click()
            second_editor = second_row.locator(".permission-editor")
            await expect(second_editor).to_contain_text("服务未运行")
            await expect(second_editor.get_by_role("switch")).to_have_count(0)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_panel_warns_before_second_public_route(self):
        from playwright.async_api import async_playwright, expect

        await asyncio.gather(self.api("start"), self.api("start", "second"))
        await self.api("public", confirm=["get_courses", "get_todos"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(service_workers="block")
            page.set_default_timeout(5000)
            await page.goto(self.panel + "/#" + ticket)
            root = page.locator("#overview-pane")
            second_row = root.locator('article[data-sid="second"]')
            demo_row = root.locator('article[data-sid="demo"]')
            await second_row.locator("button.row").click()
            await second_row.get_by_role("button", name="开启公网访问").click()
            dialog = page.get_by_role("dialog")
            await expect(dialog).to_contain_text("demo")
            await expect(dialog).to_contain_text("重新配对")
            await dialog.get_by_role("button", name="取消").click()
            await expect(second_row.locator(".remote")).to_have_text("未开放")
            self.assertIsNone(self.hub.backends["second"].grant)
            await second_row.get_by_role("button", name="开启公网访问").click()
            await dialog.get_by_role("button", name="开启路由").click()
            await expect(second_row.locator(".remote")).to_have_text("待接入")
            await expect(second_row.get_by_role("button", name="关闭公网访问")).to_be_visible()
            await demo_row.locator("button.row").click()
            await demo_row.get_by_role("button", name="关闭公网访问").click()
            await page.locator("#confirm").click()
            await expect(demo_row.locator(".remote")).to_have_text("未开放")
            self.assertIsNone(self.hub.backends["demo"].grant)
            await second_row.locator("button.row").click()
            await expect(second_row.locator(".remote")).to_have_text("待接入")
            await expect(second_row.get_by_role("button", name="关闭公网访问")).to_be_visible()
            await second_row.get_by_role("button", name="关闭公网访问").click()
            await page.locator("#confirm").click()
            await second_row.get_by_role("button", name="开启公网访问").click()
            await expect(dialog).not_to_contain_text("demo")
            await dialog.get_by_role("button", name="取消").click()
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_manual_copy(self):
        from playwright.async_api import async_playwright, expect

        await self.api("start")
        await self.api("public", confirm=["get_courses", "get_todos"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(service_workers="block", viewport={"width": 390, "height": 840})
            page.set_default_timeout(5000)
            # Isolate the OS clipboard. Only synthetic credentials are used here.
            await page.add_init_script(
                "Object.defineProperty(navigator,'clipboard',{value:{writeText:async t=>window.mockCopy=t}})"
            )
            await page.goto(self.panel + "/#" + ticket)
            root = page.locator("#overview-pane")
            demo_row = root.locator('article[data-sid="demo"]')
            await demo_row.locator("button.row").click()
            await page.locator("#service-sections").get_by_text("手动配置 OAuth（可选）").click()
            password = page.get_by_role("button", name="复制客户端密码")
            await expect(password).to_be_disabled()
            await page.get_by_role("button", name="复制客户端 ID").click()
            await expect(password).to_be_enabled()
            cid = await page.evaluate("window.mockCopy")
            await password.click()
            await expect(page.locator(".manual [role=status]")).to_contain_text("用戶端密碼")
            secret = await page.evaluate("window.mockCopy")
            self.assertTrue(
                cid
                and secret
                and cid != secret
                and self.hub.backends["demo"].grant.manual_secret(cid) == secret
            )
            markup = await page.content()
            self.assertFalse(cid in markup or secret in markup)
            self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            await page.evaluate("() => {navigator.clipboard.writeText = async () => {throw Error()}}")
            await password.click()
            await expect(page.locator("#manual-status")).to_contain_text("自动复制失败")
            field = page.locator("#manual-value")
            for label, expected in [("显示 ID 手动复制", cid), ("显示密码手动复制", secret)]:
                await page.get_by_role("button", name=label).click()
                self.assertTrue(await field.input_value() == expected)
                self.assertNotIn(expected, await page.content())
                await page.keyboard.press("Escape")
                await expect(field).to_have_count(0)
            await demo_row.get_by_role("button", name="关闭公网访问").click()
            await page.locator("#confirm").click()
            await expect(password).to_have_count(0)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_course_link_progress_dialog_and_card(self):
        from playwright.async_api import async_playwright, expect

        self.hub.tunnel = Tunnel(self.hub)
        sid = "superstar_checker"
        backend = self.hub.backends[sid]
        backend.spec = self.store.settings.servers["demo"].model_copy(
            update={"public_id": "xxt", "allowed_tools": ["get_courses"]}
        )
        await self.api("start", sid)
        await self.api("public", sid, confirm=["get_courses"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(service_workers="block", viewport={"width": 375, "height": 812})
            page.set_default_timeout(8500)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script(
                "Object.defineProperty(navigator,'clipboard',{value:{writeText:async t=>window.mockCopy=t}})"
            )
            await page.goto(self.panel + "/#" + ticket)
            await page.locator('#overview-pane article[data-sid="superstar_checker"] button.row').click()
            await page.locator("[data-op=course-link]").click()
            await page.locator("#confirm").click()
            progress = page.locator("#course-progress")
            await expect(progress).to_contain_text("尚未收到有效请求")
            await expect(progress).to_contain_text("完整临时地址")
            await expect(progress).to_contain_text("转发")
            await expect(progress).to_contain_text("15 分钟")
            await expect(page.locator("#link-approve")).to_be_hidden()
            link = await page.evaluate("window.mockCopy")
            key = link.rsplit("/", 1)[1]
            self.assertNotIn(key, await page.content())
            url = self.edge + urlsplit(link).path
            headers = {**self.host, "Accept": "application/json, text/event-stream"}

            rejected_head = await self.client.head(url, headers={**headers, "Authorization": "Bearer invalid"})
            self.assertEqual(rejected_head.status_code, 403)
            await expect(progress).to_contain_text("HEAD")
            await expect(progress).to_contain_text("HTTP 403")
            await expect(progress).to_contain_text("其他设置留空")
            self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
            await expect(progress).to_contain_text("HTTP 403")
            await expect(progress).not_to_contain_text("HTTP 405")
            self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)
            await expect(progress).to_contain_text("已到达临时地址")
            await expect(progress).not_to_contain_text("HTTP 403")
            rejected = await self.client.post(
                url,
                headers={**headers, "Authorization": "Bearer invalid"},
                json={"jsonrpc": "2.0", "id": 30, "method": "tools/list", "params": {}},
            )
            self.assertEqual(rejected.status_code, 403)
            await expect(progress).to_contain_text("POST")
            await expect(progress).to_contain_text("HTTP 403")
            await expect(progress).to_contain_text("其他设置留空")
            self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
            await expect(progress).to_contain_text("HTTP 403")
            await expect(progress).not_to_contain_text("HTTP 405")
            self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)
            await expect(progress).to_contain_text("HTTP 403")
            init = {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "PRIVATE_EDGE", "version": "1"},
                },
            }
            self.assertEqual((await self.client.post(url, headers=headers, json=init)).status_code, 200)
            await expect(progress).to_contain_text("已收到初始化请求")
            await expect(progress).to_contain_text("正在等待读取工具清单")
            await expect(progress).to_contain_text("若长时间没有变化")
            await expect(progress).not_to_contain_text("不代表应用已保存")
            await expect(progress).not_to_contain_text("HTTP 403")
            await expect(progress).not_to_contain_text("Gemini 已保存")
            self.assertFalse(backend.grant.course_link.seen)
            notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            self.assertEqual((await self.client.post(url, headers=headers, json=notification)).status_code, 202)
            await expect(progress).to_contain_text("初始化完成通知")
            await expect(progress).to_contain_text("正在等待工具清单")
            await expect(progress).to_contain_text("若长时间没有变化")
            await expect(progress).to_contain_text("用原地址重新连接")

            await page.get_by_role("button", name="完成", exact=True).click()
            await expect(page.locator("#course-address")).to_have_count(0)
            card = page.locator(".course")
            await expect(card.locator(".connection-progress")).to_contain_text("初始化完成通知")
            await expect(page.locator("[data-op=course-approve]")).to_have_count(0)
            self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
            await expect(card.locator(".connection-progress")).to_contain_text("初始化完成通知")
            await expect(card.locator(".connection-progress")).not_to_contain_text("HTTP 405")
            response = await self.client.post(
                url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 32, "method": "tools/list", "params": {}},
            )
            self.assertEqual(response.status_code, 200)
            await expect(card).to_contain_text("已收到工具清单请求")
            await expect(page.locator("[data-op=course-approve]")).to_be_visible()
            await expect(card).not_to_contain_text("HTTP 405")
            self.assertFalse(backend.grant.course_link.active)
            await page.locator("[data-op=course-approve]").click()
            await page.locator("#confirm").click()
            await expect(card).to_contain_text("已允许查询课程")
            self.assertTrue(backend.grant.course_link.active)
            self.assertNotIn("PRIVATE_EDGE", await page.content())
            self.assertNotIn(key, await page.content())
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_preview_and_revoke_course_link(self):
        from playwright.async_api import async_playwright, expect

        self.hub.tunnel = Tunnel(self.hub)
        sid = "superstar_checker"
        b = self.hub.backends[sid]
        b.spec = self.store.settings.servers["demo"].model_copy(
            update={"public_id": "xxt", "allowed_tools": ["get_courses"]}
        )
        await self.api("start", sid)
        await self.api("public", sid, confirm=["get_courses"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
            page.set_default_timeout(6500)
            await page.add_init_script(
                "Object.defineProperty(navigator,'clipboard',{value:{writeText:async t=>window.mockCopy=t}})"
            )
            await page.goto(self.panel + "/#" + ticket)
            await page.locator('#overview-pane article[data-sid="superstar_checker"] button.row').click()
            await expect(page.locator("[data-op=pair]")).to_be_hidden()
            await page.locator("[data-op=course-link]").click()
            await page.locator("#confirm").click()
            card = page.locator(".course")
            await expect(card).to_contain_text("当前不能查课程")
            link = await page.evaluate("window.mockCopy")
            self.assertTrue(link.startswith(BASE + "/session/"))
            self.assertNotIn(link.split("/")[-1], await page.content())
            address = page.locator("#course-address")
            await expect(address).to_be_hidden()
            await page.get_by_role("button", name="显示地址").click()
            self.assertTrue(await address.input_value() == link)
            await page.get_by_role("button", name="完成", exact=True).click()
            await expect(address).to_have_count(0)
            await expect(page.locator("[data-op=course-approve]")).to_have_count(0)
            headers = {**self.host, "Accept": "application/json, text/event-stream"}
            url = self.edge + urlsplit(link).path
            async with (
                httpx.AsyncClient(headers=headers, trust_env=False) as client,
                streamable_http_client(url, http_client=client) as streams,
                ClientSession(*streams[:2]) as session,
            ):
                initial = await session.initialize()
                self.assertEqual(initial.serverInfo.name, "xxt")
                self.assertEqual([t.name for t in (await session.list_tools()).tools], ["get_courses"])
                self.assertTrue((await session.call_tool("get_courses", {})).isError)
                await expect(card).to_contain_text("已收到工具清单请求", timeout=8500)
                await page.locator("[data-op=course-approve]").click()
                await page.locator("#confirm").click()
                await expect(card).to_contain_text("已允许查询课程")
                self.assertTrue((await session.call_tool("get_courses", {})).structuredContent["demo"])
                self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            await page.locator("[data-op=course-revoke]").click()
            await expect(page.locator("[data-op=course-link]")).to_have_count(1)
            self.assertEqual((await self.client.head(url, headers=headers)).status_code, 404)

            # Manual copy bypasses the clipboard and stays available only in this dialog.
            await page.locator("[data-op=course-link]").click()
            await page.get_by_role("button", name="生成后手动复制").click()
            await page.get_by_role("button", name="显示地址").click()
            manual = await address.input_value()
            self.assertTrue(manual != link and manual.startswith(BASE + "/session/"))
            self.assertTrue(await page.evaluate("window.mockCopy") == link)
            self.assertTrue(b.grant.course_link.matches(manual.rsplit("/", 1)[1]))
            approve = page.locator("[data-op=course-dialog-approve]")
            await expect(approve).to_be_hidden()
            response = await self.client.post(
                self.edge + urlsplit(manual).path,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            self.assertEqual(response.status_code, 200)
            await expect(approve).to_be_visible(timeout=8500)
            self.assertFalse(b.grant.course_link.active)
            await approve.click()
            await expect(address).to_have_count(0)
            await page.locator("#confirm").click()
            await expect(card).to_contain_text("已允许查询课程")
            await page.locator("[data-op=course-revoke]").click()

            # A rejected clipboard write can be recovered without issuing another link.
            await page.evaluate("() => {navigator.clipboard.writeText = async () => {throw Error()}}")
            await page.locator("[data-op=course-link]").click()
            await page.locator("#confirm").click()
            await expect(page.get_by_role("dialog")).to_contain_text("自动复制失败")
            await page.get_by_role("button", name="显示地址").click()
            key = (await address.input_value()).rsplit("/", 1)[1]
            self.assertTrue(b.grant.course_link.matches(key))
            await self.api("course-revoke", sid, nonce=b.grant.course_link.nonce)
            await expect(address).to_have_count(0, timeout=8500)
            await browser.close()

    async def test_probe_and_startup_settings(self):
        await self.api("probe", status=409)
        await self.api("start")
        # The plain loopback handshake must not read a CA bundle on the shared event loop.
        with patch('ssl.create_default_context', wraps=ssl.create_default_context) as load_roots:
            probe = await self.api("probe")
            load_roots.assert_not_called()
        self.assertEqual(probe, {"protocol": "2025-11-25", "count": 2})
        self.assertNotIn("工具调用完成", str(self.hub.events))
        await self.api("autostart", enabled=True)
        self.assertTrue(Store(self.store.path).settings.servers["demo"].enabled)
        await self.api("stop")
        self.assertTrue(Store(self.store.path).settings.servers["demo"].enabled)
        await self.api("autostart", enabled=False)
        self.assertFalse(Store(self.store.path).settings.servers["demo"].enabled)

    async def test_tool_edits_require_current_service_revision_when_supplied(self):
        await self.api("start")
        await self.api("start", "second")
        demo = self.hub.backends["demo"]
        original = demo.info()["tools_revision"]
        self.assertIs(type(original), int)
        await self.api("tools", "second", status=409, allowed=[], tools_revision=original)
        await self.api("tools", allowed=["echo"], tools_revision=original)
        await self.api("tools", status=409, allowed=[], tools_revision=original)
        self.assertEqual(demo.allowed(), ["echo"])
        local = demo.info()["tools_revision"]
        await self.api("public", confirm=["echo"])
        await self.api("tools", status=409, allowed=[], tools_revision=local)
        self.assertTrue(demo.grant)
        published = demo.info()["tools_revision"]
        await self.api("tools", allowed=["get_courses"], tools_revision=published)
        self.assertFalse(demo.grant)
        before_restart = demo.info()["tools_revision"]
        await self.api("restart")
        await self.api("tools", status=409, allowed=[], tools_revision=before_restart)
        await self.api("tools", status=409, allowed=[], tools_revision=None)
        self.assertEqual(demo.allowed(), ["get_courses"])
        # The classic panel still uses the original API.
        await self.api("tools", allowed=["echo"])
        self.assertEqual(demo.allowed(), ["echo"])
        await self.api("stop")
        await self.api("tools", status=409, allowed=[], tools_revision=demo.info()["tools_revision"])

    async def test_queued_call_checks_live_grant(self):
        await self.api("start")
        backend = self.hub.backends["demo"]
        async with backend.serial:
            call = asyncio.create_task(self.rpc("tools/call", {"name": "get_todos", "arguments": {}}))
            await asyncio.sleep(0.12)
            self.assertFalse(call.done())
            await self.api("tools", allowed=["get_courses"])
        result = await call
        self.assertTrue(result["isError"])
        self.assertNotIn("工具调用完成", str(self.hub.events))

    async def test_failed_launch_does_not_break_other_routes(self):
        bad = self.hub.backends["second"]
        bad.spec.command = str(self.store.path.parent / "missing PRIVATE_PATH.exe")
        await self.api("start", "second", status=409)
        self.assertEqual(bad.state, "error")
        self.assertNotIn("PRIVATE_PATH", str(await self.api("state")))
        await self.api("start")
        self.assertEqual(len((await self.rpc())["tools"]), 2)
        await self.api("public", confirm=["get_courses"], status=409)
        await self.rpc(public=True, status=404)


class FunnelTests(unittest.TestCase):
    def test_preflight_rejects_existing_8443(self):
        from gateway.funnel import in_use

        self.assertFalse(in_use({}))
        self.assertFalse(in_use({"TCP": {"443": {"HTTPS": True}}}))
        self.assertTrue(in_use({"Foreground": {"id": {"TCP": {"8443": {}}}}}))
        self.assertTrue(in_use({"Web": {"example.ts.net:8443": {}}}))
        with self.assertRaises(TypeError):
            in_use(None)
