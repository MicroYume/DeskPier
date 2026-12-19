"""Workspaces use real Windows files and an isolated gateway, never the installed servers."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from time import time
from unittest.mock import patch

import httpx

from gateway.config import ROOT, Store, UserError
from gateway.runtime import Hub
from gateway.server import bind, serve
from gateway.workspace import READ, REQUESTS, inspect_folder
from gateway.workspace.storage import LIMIT, Tree


def temp(case):
    folder = tempfile.TemporaryDirectory(prefix="gateway-ws-")
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


@unittest.skipUnless(os.name == "nt", "Windows files")
class Files(unittest.TestCase):
    def setUp(self):
        self.root = temp(self)

    def test_fixed_root_and_identity(self):
        for p in (
            self.root.anchor,
            str(Path.home()),
            str(ROOT),
            str(ROOT / "tests"),
            "relative",
            r"\\server\share",
            str(self.root / ".."),
        ):
            with self.subTest(path=p), self.assertRaises(UserError):
                inspect_folder(p)
        project = self.root / "project"
        project.mkdir()
        spec = inspect_folder(str(project))
        project.rename(self.root / "moved")
        project.mkdir()
        with self.assertRaises(UserError), Tree(str(project), spec.identity):
            self.fail("identity check did not run")

    def test_paths_hidden_files_links_and_nontext(self):
        import _winapi

        import win32api
        import win32con

        external = temp(self)
        (external / "outside").write_text("private")
        _winapi.CreateJunction(str(external), str(self.root / "junction"))
        (self.root / "linked").hardlink_to(external / "outside")
        for name, data in [
            ("binary", b"x\0y"),
            ("bad", b"\xff"),
            ("large", b"a" * (LIMIT + 1)),
            ("hidden", b"hide"),
            (".env.dev", b"secret"),
            ("creds.PEM", b"secret"),
        ]:
            (self.root / name).write_bytes(data)
        win32api.SetFileAttributes(str(self.root / "hidden"), win32con.FILE_ATTRIBUTE_HIDDEN)
        with Tree(str(self.root)) as t:
            for name in (
                "..",
                "a/../b",
                "a/./b",
                "/x",
                r"\a",
                r"C:\some",
                "x:y",
                "x.",
                "x ",
                "CON.txt",
                "nul",
                "lpt1",
                "com¹.log",
                "a//b",
                "x\u202e.txt",
                "junction/outside",
                "linked",
                "binary",
                "bad",
                "large",
                "hidden",
                ".env.dev",
                "creds.PEM",
            ):
                with self.subTest(name=name), self.assertRaises(UserError):
                    t.query("read_text", {"path": name})
            visible = {x["path"] for x in t.query("list_directory", {})["items"]}
            self.assertEqual(visible, {"binary", "bad", "large"})
            self.assertFalse(t.query("search_text", {"query": "private"})["items"])
            with self.assertRaises(UserError):
                t.apply({"junction/new": None}, {"junction/new": "x"})
        self.assertFalse((external / "new").exists())

    def test_ignore_and_recursive_search(self):
        folder = self.root / "子目录"
        folder.mkdir()
        for file in ("file.txt", "secret.txt", "foo.tmp"):
            (folder / file).write_bytes("one\r\n匹配ABC".encode())
        ignore = self.root / ".mcpignore"
        ignore.write_text("# private\n子目录/SECRET.txt\n*.tmp\n", "utf8")
        with Tree(str(self.root)) as t:
            self.assertEqual(
                t.query("search_text", {"query": "abc"})["items"],
                [{"path": "子目录/file.txt", "line": 2, "text": "匹配ABC"}],
            )
            self.assertEqual(t.query("stat_path", {"path": "子目录"})["type"], "directory")
            self.assertEqual(t.query("read_text", {"path": "子目录/file.txt"})["text"], "one\r\n匹配ABC")
            for name in ("子目录/secret.txt", "子目录/foo.tmp", ".mcpignore"):
                with self.assertRaises(UserError):
                    t.snapshot(name)
        ignore.write_text("!negation")
        with self.assertRaises(UserError):
            inspect_folder(str(self.root))


@unittest.skipUnless(os.name == "nt", "Windows workspace")
class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = temp(self)
        self.store = Store(temp(self) / "servers.json")
        self.store.settings.servers["demo"].enabled = False
        self.hub = Hub(self.store, "https://gateway.example.ts.net:8443")
        socks = [bind(0) for _ in range(3)]
        self.local, self.panel, self.edge = [f"http://127.0.0.1:{s.getsockname()[1]}" for s in socks]
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, socks, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)
        self.sid = ""
        self.file = self.root / "hello.txt"
        self.file.write_bytes(b"hello\r\n")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 20)

    @property
    def backend(self):
        return self.hub.backends[self.sid]

    async def api(self, op, *, status=200, sid=None, **params):
        r = await self.client.post(
            self.panel + "/api/" + op,
            json={"id": sid or self.sid, **params},
            headers={"Authorization": "Bearer " + self.hub.admin_token},
        )
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def setup_folder(self, write=True):
        self.sid = (await self.api("add-folder", path=str(self.root)))["id"]
        if write:
            await self.api("tools", allowed=[*READ, *REQUESTS])

    async def rpc(self, name=None, *, key=None, public=False, error=False, status=200, **params):
        headers = {
            "Authorization": "Bearer " + (key or self.backend.local_token),
            "Accept": "application/json, text/event-stream",
        }
        if public:
            headers["Host"] = "gateway.example.ts.net:8443"
        url = (self.edge if public else self.local) + "/mcp/" + self.sid
        res = await self.client.post(
            url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call" if name else "tools/list",
                "params": {"name": name, "arguments": params} if name else {},
            },
        )
        self.assertEqual(res.status_code, status, res.text[:256])
        if status != 200:
            return None
        data = res.json()["result"]
        if not name:
            return [t["name"] for t in data["tools"]]
        self.assertEqual(bool(data.get("isError")), error, str(data)[:256])
        text = data["content"][0]["text"]
        self.assertNotIn(str(self.root), text)
        return text if error else json.loads(text)

    async def request(self, name="write_text", **kwargs):
        data = await self.rpc(name, **(kwargs or {"path": "hello.txt", "text": "PRIVATE_CONTENT"}))
        self.assertEqual(data["status"], "pending")
        return data["request_id"]

    async def decide(self, key, undo=False, status=200):
        p = await self.api("history-preview" if undo else "review", request_id=key)
        return await self.api(
            "undo" if undo else "approve", request_id=key, confirm=p["confirm"], status=status
        )

    async def test_defaults_reload_isolation_and_removal(self):
        await self.setup_folder(False)
        self.assertEqual(await self.rpc(), list(READ))
        self.assertFalse(self.backend.grant)
        self.assertEqual((await self.api("probe"))["count"], 4)
        self.assertEqual((await self.rpc("read_text", path="hello.txt"))["text"], "hello\r\n")
        await self.rpc("write_text", path="hello.txt", text="x", error=True)
        await self.rpc("list_directory", extra="x", error=True)
        (self.root / "inner").mkdir()
        for path in [self.root, self.root / "inner"]:
            await self.api("add-folder", path=str(path), status=409)
        second = (await self.api("add-folder", path=str(temp(self)), title="乙"))["id"]
        await self.rpc(key=self.hub.backends[second].local_token, status=401)
        await self.api("autostart", enabled=True)
        spec = Store(self.store.path).settings.servers[self.sid]
        self.assertEqual(spec.workspace.path, str(self.root))
        self.assertTrue(spec.enabled)
        await self.api("stop")
        await self.api("remove")
        self.assertTrue(self.file.exists())
        self.assertNotIn(self.sid, Store(self.store.path).settings.servers)

    async def test_preview_approval_and_history(self):
        await self.setup_folder()
        k = await self.request()
        self.assertEqual(self.file.read_bytes(), b"hello\r\n")
        self.assertEqual((await self.rpc("request_status", request_id=k))["status"], "pending")
        self.assertNotIn("PRIVATE_CONTENT", str(await self.api("state")))
        await self.api("approve", request_id=k, confirm=k, status=409)
        p = await self.api("review", request_id=k)
        self.assertIn("+ PRIVATE_CONTENT", p["diff"])
        self.assertIn("- hello", p["diff"])
        await self.api("approve", request_id=k, confirm=p["confirm"])
        await self.api("approve", request_id=k, confirm=p["confirm"], status=409)
        self.assertEqual(self.file.read_text(), "PRIVATE_CONTENT")
        self.assertEqual((await self.rpc("request_status", request_id=k))["status"], "completed")
        j = self.backend.workspace.journal
        self.assertNotIn(b"PRIVATE_CONTENT", j.path.read_bytes())
        j.entries = []
        await self.api("restart")
        self.assertEqual(j.entries[0]["id"], k)
        await self.api("undo", request_id=k, confirm=k, status=409)
        await self.decide(k, undo=True)
        self.assertEqual(self.file.read_bytes(), b"hello\r\n")
        self.assertNotIn("PRIVATE_CONTENT", str(await self.api("state")))
        await self.api("stop")
        await self.api("remove")
        self.assertFalse(j.path.exists())

    async def test_operations_and_reverse_order(self):
        await self.setup_folder()
        operations = [
            ("make_directory", {"path": "sub"}),
            ("write_text", {"path": "sub/a", "text": "alpha"}),
            ("edit_text", {"path": "sub/a", "find": "alpha", "replacement": "beta"}),
            ("copy_file", {"path": "sub/a", "destination": "sub/b"}),
            ("move_file", {"path": "sub/b", "destination": "moved"}),
            ("trash_file", {"path": "sub/a"}),
        ]
        keys = []
        for name, params in operations:
            k = await self.request(name, **params)
            await self.decide(k)
            keys.append(k)
        self.assertEqual((self.root / "moved").read_text(), "beta")
        self.assertFalse((self.root / "sub/a").exists())
        for k in reversed(keys):
            await self.decide(k, undo=True)
        self.assertEqual(list(self.root.iterdir()), [self.file])

    async def test_conflicts_and_ignore_changes(self):
        await self.setup_folder()
        k = await self.request()
        self.file.write_text("external change")
        await self.decide(k, status=409)
        self.assertEqual(self.file.read_text(), "external change")
        self.assertEqual((await self.rpc("request_status", request_id=k))["status"], "failed")
        k = await self.request()
        await self.decide(k)
        self.file.write_text("more changes")
        await self.decide(k, undo=True, status=409)
        self.assertEqual(self.file.read_text(), "more changes")
        k = await self.request()
        (self.root / ".mcpignore").write_text("hello.txt")
        await self.decide(k, status=409)
        self.assertEqual(self.file.read_text(), "more changes")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

    async def test_expiration_rejection_revocations(self):
        await self.setup_folder()
        k = await self.request()
        await self.api("reject", request_id=k)
        self.assertEqual((await self.rpc("request_status", request_id=k))["status"], "rejected")
        k = await self.request()
        self.backend.workspace.pending[k]["expires"] = 0
        await self.api("review", request_id=k, status=409)
        for op, params in [("rotate", {}), ("restart", {}), ("tools", {"allowed": list(READ)})]:
            k = await self.request()
            p = await self.api("review", request_id=k)
            await self.api(op, **params)
            await self.api("approve", request_id=k, confirm=p["confirm"], status=409)
        self.assertEqual(await self.rpc(), list(READ))
        self.assertEqual(self.file.read_bytes(), b"hello\r\n")

    async def test_workspace_public_protocol_probe_and_oauth_boundary(self):
        await self.setup_folder()
        names = await self.rpc()
        await self.api("public", confirm=names)
        headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
        path = "/mcp/" + self.sid
        url = self.edge + path
        challenge = await self.client.head(url, headers=headers)
        self.assertEqual(challenge.status_code, 401)
        self.assertIn("oauth-protected-resource" + path, challenge.headers["www-authenticate"])
        init = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "PRIVATE_CLIENT", "version": "1"},
                "capabilities": {},
            },
        }
        listed = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
        call = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "id": 2,
            "params": {"name": "read_text", "arguments": {"path": "hello.txt"}},
        }
        ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        with patch.object(self.backend.mcp, "handle_request") as backend:
            first = await self.client.post(url, headers=headers, json=init)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["cache-control"], "no-store")
            self.assertEqual(first.json()["id"], 0)
            result = first.json()["result"]
            self.assertEqual(result["serverInfo"]["name"], self.sid)
            for private in (self.root.name, "hello.txt", "PRIVATE_CLIENT", *names):
                self.assertNotIn(private, first.text)
            self.assertEqual((await self.client.post(url, headers=headers, json=ready)).status_code, 202)
            self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
            for body in (
                listed,
                call,
                [call, init],
                {**init, "params": {}},
                {**init, "result": {}},
                {**ready, "id": 3},
                {**listed, "method": "ping"},
            ):
                refused = await self.client.post(url, headers=headers, json=body)
                self.assertEqual(refused.status_code, 401)
                self.assertEqual(refused.headers["www-authenticate"], challenge.headers["www-authenticate"])
            mixed = json.dumps(init).replace('"method":', '"method":"tools/call","method":')
            self.assertEqual((await self.client.post(url, headers=headers, content=mixed)).status_code, 401)
            for auth in ("Bearer invalid", "Basic invalid", "Bearer " + self.backend.local_token):
                refused = await self.client.post(url, headers={**headers, "Authorization": auth}, json=init)
                self.assertEqual(refused.status_code, 401)
                self.assertIn("invalid_token", refused.headers["www-authenticate"])
            local = await self.client.post(self.local + path, json=init)
            self.assertEqual(local.status_code, 401)
            backend.assert_not_called()
        self.assertNotIn("PRIVATE_CLIENT", str(self.hub.events))
        key = self.backend.grant.issue("test-client").access_token
        auth_headers = {**headers, "Authorization": "Bearer " + key}
        authorized = await self.client.post(url, headers=auth_headers, json=init)
        self.assertEqual(authorized.json(), first.json())
        self.assertEqual(await self.rpc(public=True, key=key), names)
        self.assertIn("公网读取工具清单", str(self.hub.events))
        await self.api("private")
        self.assertEqual((await self.client.post(url, headers=headers, json=init)).status_code, 404)
        await self.rpc(public=True, key=key, status=404)

    async def test_workspace_can_require_authorization_before_initialize(self):
        await self.setup_folder(False)
        self.backend.spec.public_handshake = False
        self.store.save()
        saved = Store(self.store.path).settings.servers[self.sid]
        self.assertFalse(saved.allow_protocol_probe)
        await self.api("public", confirm=await self.rpc())
        r = await self.client.get(
            self.edge + "/mcp/" + self.sid, headers={"Host": "gateway.example.ts.net:8443"}
        )
        self.assertEqual(r.status_code, 401)

    def link_client(self, url, headers):
        async def post(name=None, **args):
            body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            if name:
                body.update(method="tools/call", params={"name": name, "arguments": args})
            r = await self.client.post(url, headers=headers, json=body)
            self.assertEqual(r.status_code, 200)
            self.assertIn("no-store", r.headers["cache-control"])
            return r.json()["result"]

        return post

    async def expand_service(self, page, sid=None):
        from playwright.async_api import expect

        sid = sid or self.sid
        row = page.locator(f'#overview-pane article[data-sid="{sid}"]')
        await expect(row).to_be_visible()
        toggle = row.locator("button.row")
        if await toggle.get_attribute("aria-expanded") != "true":
            await toggle.click()
        await expect(toggle).to_have_attribute("aria-expanded", "true")
        await expect(page.locator("#service-sections")).to_have_attribute("data-sid", sid)
        return row

    async def test_workspace_link_local_consent_limited_tools_and_revocation(self):
        await self.setup_folder()
        await self.api("workspace-link", status=409)
        names = await self.rpc()
        await self.api("public", confirm=names)
        tools = [k for k in names if k != "request_tests"]
        self.assertEqual(self.backend.info()["workspace_link_tools"], tools)
        await self.api("workspace-link", confirm=names, status=409)
        await self.api("workspace-link", sid="demo", confirm=tools, status=409)
        await self.api("course-link", confirm=["get_courses"], status=409)
        issued = await self.api("workspace-link", confirm=tools)
        await self.api("workspace-link", confirm=tools, status=409)
        nonce = issued["nonce"]
        key = issued["value"].rsplit("/", 1)[1]
        url = self.edge + "/session/" + key
        h = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}

        post = self.link_client(url, h)

        meta = self.edge + "/.well-known/oauth-protected-resource"
        self.assertEqual((await self.client.get(meta, headers=h)).status_code, 404)
        self.assertEqual((await self.client.get(meta + "/mcp/" + self.sid, headers=h)).status_code, 200)
        await self.api("workspace-approve", nonce=nonce, confirm=tools, status=409)
        self.assertEqual((await self.client.head(url, headers=h)).status_code, 200)
        self.assertEqual((await self.client.head(url + "?a=1", headers=h)).status_code, 404)
        self.assertEqual(
            (await self.client.head(url, headers={**h, "Authorization": "Bearer invalid"})).status_code, 403
        )
        await self.rpc(public=True, key=key, status=401)
        await self.rpc(key=key, status=401)
        listed = await post()
        self.assertEqual([t["name"] for t in listed["tools"]], tools)
        self.assertNotIn(self.root.name, str(listed))
        with patch.object(self.backend.workspace, "prepare") as prepare:
            for tool in ["read_text", "list_directory", "write_text", "request_tests"]:
                self.assertTrue((await post(tool, path="hello.txt"))["isError"])
            prepare.assert_not_called()
        await self.api("workspace-approve", nonce="stale", confirm=tools, status=409)
        await self.api("workspace-approve", nonce=nonce, confirm=names, status=409)
        await self.api("course-approve", nonce=nonce, status=409)
        await self.api("workspace-approve", nonce=nonce, confirm=tools)
        await self.api("workspace-approve", nonce=nonce, confirm=tools, status=409)
        self.assertTrue((await post("request_tests"))["isError"])
        self.assertTrue((await post("read_text", path="../hello.txt"))["isError"])
        self.assertIn("hello", (await post("read_text", path="hello.txt"))["content"][0]["text"])
        item = await post("write_text", path="hello.txt", text="changed")
        req = json.loads(item["content"][0]["text"])["request_id"]
        self.assertEqual(self.file.read_bytes(), b"hello\r\n")
        await self.rpc("request_status", request_id=req, error=True)
        await self.decide(req)
        self.assertEqual(self.file.read_text(), "changed")
        item = await post("write_text", path="hello.txt", text="blocked")
        req = json.loads(item["content"][0]["text"])["request_id"]
        self.assertNotIn(key, str(await self.api("state")) + self.store.path.read_text("utf8"))
        await self.api("workspace-revoke", nonce="stale", status=409)
        await self.api("workspace-revoke", nonce=nonce)
        await self.api("review", request_id=req, status=409)
        self.assertEqual((await self.client.head(url, headers=h)).status_code, 404)
        self.assertEqual((await self.client.get(meta, headers=h)).status_code, 200)
        self.assertEqual(self.file.read_text(), "changed")

    async def test_temporary_link_progress_retry_isolation_and_consent(self):
        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
        init = {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "PRIVATE_CLIENT", "version": "1"},
            },
        }
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        listed = {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {}}

        issued = await self.api("workspace-link", confirm=names)
        key = issued["value"].rsplit("/", 1)[1]
        url = self.edge + "/session/" + key
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "waiting")
        self.assertNotIn("last_error", state)
        await self.api("workspace-approve", nonce=issued["nonce"], confirm=names, status=409)

        rejected_head = await self.client.head(url, headers={**headers, "Authorization": "Bearer invalid"})
        self.assertEqual(rejected_head.status_code, 403)
        head_failed = await self.workspace_link_state()
        self.assertEqual(head_failed["progress"], "reached")
        self.assertEqual(head_failed["last_error"], {"method": "HEAD", "status": 403})
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        self.assertEqual(await self.workspace_link_state(), head_failed)
        self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)
        state = await self.workspace_link_state()
        self.assertEqual((state["progress"], state.get("last_error")), ("reached", None))
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        self.assertEqual(await self.workspace_link_state(), state)

        rejected = await self.client.post(url, headers={**headers, "Authorization": "Bearer invalid"}, json=init)
        self.assertEqual(rejected.status_code, 403)
        failed = await self.workspace_link_state()
        self.assertEqual(failed["progress"], "reached")
        self.assertEqual(failed["last_error"], {"method": "POST 未完整观测", "status": 403})
        rejected_head = await self.client.head(url, headers={**headers, "Authorization": "Bearer invalid"})
        self.assertEqual(rejected_head.status_code, 403)
        self.assertEqual(await self.workspace_link_state(), failed)
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        self.assertEqual(await self.workspace_link_state(), failed)
        self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)
        self.assertEqual(await self.workspace_link_state(), failed)
        self.assertEqual(
            (await self.client.get(self.edge + "/.well-known/oauth-protected-resource", headers=headers)).status_code,
            404,
        )
        self.assertEqual(await self.workspace_link_state(), failed)
        from gateway import http as gateway_http

        original_probe = gateway_http.passive_probe
        labels = []

        def counted_probe(request, receive):
            observed_receive, label = original_probe(request, receive)

            def counted_label():
                value = label()
                labels.append(value)
                return value

            return observed_receive, counted_label

        with patch("gateway.http.passive_probe", counted_probe):
            response = await self.client.post(url, headers=headers, json=init)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(labels, ["POST initialize"])
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "initialize", str(self.hub.events))
        self.assertNotIn("last_error", state)
        self.assertFalse(state["seen"])
        self.assertFalse(state["active"])
        self.assertNotIn("PRIVATE_CLIENT", str(state) + str(self.hub.events))
        self.assertNotIn(key, str(state) + str(self.hub.events))
        await self.api("workspace-approve", nonce=issued["nonce"], confirm=names, status=409)

        rejected = await self.client.post(url, headers={**headers, "Authorization": "Bearer invalid"}, json=init)
        self.assertEqual(rejected.status_code, 403)
        failed = await self.workspace_link_state()
        self.assertEqual(failed["progress"], "initialize")
        self.assertEqual(failed["last_error"]["status"], 403)
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        self.assertEqual(await self.workspace_link_state(), failed)
        self.assertEqual((await self.client.head(url, headers=headers)).status_code, 200)
        self.assertEqual(await self.workspace_link_state(), failed)
        self.assertEqual((await self.client.post(url, headers=headers, json=notification)).status_code, 202)
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "initialized")
        self.assertNotIn("last_error", state)
        self.assertFalse(state["seen"])

        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "initialized")
        self.assertNotIn("last_error", state)
        response = await self.client.post(url, headers=headers, json=listed)
        self.assertEqual(response.status_code, 200)
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "listed")
        self.assertNotIn("last_error", state)
        self.assertTrue(state["seen"])
        self.assertFalse(state["active"])
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 405)
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "listed")
        self.assertNotIn("last_error", state)
        await self.api("workspace-approve", nonce=issued["nonce"], confirm=names)
        state = await self.workspace_link_state()
        self.assertEqual(state["progress"], "active")
        self.assertNotIn("last_error", state)
        self.assertTrue(state["active"])

        await self.api("workspace-revoke", nonce=issued["nonce"])
        replacement = await self.api("workspace-link", confirm=names)
        replacement_url = self.edge + "/session/" + replacement["value"].rsplit("/", 1)[1]
        self.assertEqual((await self.workspace_link_state())["progress"], "waiting")
        self.assertEqual((await self.client.post(url, headers=headers, json=listed)).status_code, 404)
        self.assertEqual((await self.workspace_link_state())["progress"], "waiting")

        other_root = temp(self)
        (other_root / "other.txt").write_text("other", "utf-8")
        other_sid = (await self.api("add-folder", path=str(other_root)))["id"]
        other = self.hub.backends[other_sid]
        await self.api("public", sid=other_sid, confirm=other.allowed())
        other_issued = await self.api(
            "workspace-link", sid=other_sid, confirm=other.workspace_link_tools()
        )
        other_url = self.edge + "/session/" + other_issued["value"].rsplit("/", 1)[1]
        await asyncio.gather(
            self.client.head(replacement_url, headers=headers),
            self.client.post(other_url, headers=headers, json=init),
        )
        current = next(b for b in (await self.api("state"))["servers"] if b["id"] == self.sid)
        other_state = next(b for b in (await self.api("state"))["servers"] if b["id"] == other_sid)
        self.assertEqual(current["workspace_link"]["progress"], "reached")
        self.assertEqual(other_state["workspace_link"]["progress"], "initialize")
        self.assertFalse(other_state["workspace_link"]["seen"])
        await self.api("workspace-revoke", nonce=replacement["nonce"])
        self.assertEqual((await self.client.head(replacement_url, headers=headers)).status_code, 404)
        other_after = next(b for b in (await self.api("state"))["servers"] if b["id"] == other_sid)
        self.assertEqual(other_after["workspace_link"], other_state["workspace_link"])

    async def open_edit_link(self):
        await self.setup_folder(False)
        names = ["read_text", "request_status", "write_text", "edit_text"]
        await self.api("tools", allowed=names)
        await self.api("public", confirm=names)
        issued = await self.api("workspace-link", confirm=names)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}

        post = self.link_client(url, headers)

        async def call(name=None, **args):
            data = await post(name, **args)
            if not name:
                return [t["name"] for t in data["tools"]]
            self.assertFalse(data.get("isError"), data)
            return json.loads(data["content"][0]["text"])

        self.assertEqual(await call(), names)
        await self.api("workspace-approve", nonce=issued["nonce"], confirm=names)
        return call

    async def test_workspace_link_edit_create_restore_and_reject(self):
        call = await self.open_edit_link()
        plan, note = self.root / "计划.md", self.root / "演示记录.txt"
        original = "# 周五演示\r\n\r\n- [x] 准备示例\r\n- [ ] 校对讲稿\r\n"
        plan.write_bytes(original.encode())
        self.assertEqual((await call("read_text", path=plan.name))["text"], original)
        with patch("gateway.workspace.history.datetime") as clock:
            clock.now.return_value.strftime.return_value = "12-15 18:11:58"
            edit = await call("edit_text", path=plan.name, find="[ ] 校对讲稿", replacement="[x] 校对讲稿")
            key = edit["request_id"]
            self.assertEqual(edit["status"], "pending")
            self.assertEqual(plan.read_bytes(), original.encode())
            review = await self.api("review", request_id=key)
            self.assertEqual(review["diff"], "@@ 计划.md · 第 4 行 @@\n- - [ ] 校对讲稿␍\n+ - [x] 校对讲稿␍")
            clock.now.return_value.strftime.return_value = "12-15 18:13:18"
            await self.api("approve", request_id=key, confirm=review["confirm"])
        self.assertEqual(self.backend.info()["workspace"]["history"][0]["time"], "12-15 18:13:18")
        self.assertEqual((await call("request_status", request_id=key))["status"], "completed")
        self.assertEqual(plan.read_bytes(), original.replace("[ ]", "[x]").encode())

        content = "已校对讲稿，待演示。"
        create = await call("write_text", path=note.name, text=content)
        self.assertFalse(note.exists())
        await self.decide(create["request_id"])
        await self.decide(key, undo=True)
        self.assertEqual((await call("read_text", path=plan.name))["text"], original)
        self.assertEqual(plan.read_bytes(), original.encode())
        self.assertEqual(note.read_bytes(), content.encode())

        overwrite = await call("write_text", path=note.name, text="此行不应写入")
        await self.api("reject", request_id=overwrite["request_id"])
        status = await call("request_status", request_id=overwrite["request_id"])
        self.assertEqual(status["status"], "rejected")
        self.assertEqual((await call("read_text", path=note.name))["text"], content)
        workspace = self.backend.info()["workspace"]
        self.assertEqual([h["op"] for h in workspace["history"]], ["undo", "write_text", "edit_text"])
        self.assertFalse(workspace["pending"])

    async def test_approval_deadline_never_exceeds_workspace_link(self):
        call = await self.open_edit_link()
        end = self.backend.info()["workspace_link"]["expires"]
        with patch("gateway.workspace.time", return_value=end - 42):
            pending = await call("write_text", path="note.txt", text="hello")
            self.assertEqual(self.backend.info()["workspace"]["pending"][0]["expires"], end)
            self.assertEqual(pending["expires"], end)
            self.assertNotIn("10 分钟", pending["message"])
            key = pending["request_id"]
            self.assertEqual((await call("request_status", request_id=key))["expires"], end)
            ticket = (await self.api("review", request_id=key))["confirm"]
        with patch("gateway.course_link.time", return_value=end):
            await self.api("approve", request_id=key, confirm=ticket, status=409)
            self.assertFalse((self.root / "note.txt").exists())

    async def workspace_link_state(self):
        state = await self.api("state")
        return next(b["workspace_link"] for b in state["servers"] if b["id"] == self.sid)

    async def test_until_stop_workspace_link_lifecycle(self):
        await self.setup_folder()
        names = await self.rpc()
        tools = [n for n in names if n != "request_tests"]
        headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
        for end in ("workspace-revoke", "private", "restart", "stop", "tools"):
            with self.subTest(end=end):
                if not self.backend.grant:
                    await self.api("public", confirm=names)
                issued = await self.api("workspace-link", confirm=tools)
                url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
                post = self.link_client(url, headers)
                await post()
                await self.api("workspace-approve", nonce=issued["nonce"], confirm=tools, duration="until_stop")
                self.assertIsNone((await self.workspace_link_state())["expires"])
                with patch("gateway.course_link.time", return_value=2_100_000_000):
                    self.assertIn("hello", (await post("read_text", path="hello.txt"))["content"][0]["text"])
                    self.assertTrue((await post("request_tests"))["isError"])
                    with patch("gateway.workspace.time", return_value=2_100_000_000):
                        result = await post("write_text", path="unapproved.txt", text="new")
                        pending = json.loads(result["content"][0]["text"])
                        self.assertEqual(pending["expires"], 2_100_000_600)
                        request_id = pending["request_id"]
                        ticket = (await self.api("review", request_id=request_id))["confirm"]
                if end == "workspace-revoke":
                    await self.api(end, nonce=issued["nonce"])
                elif end == "tools":
                    await self.api(end, allowed=["read_text"])
                else:
                    await self.api(end)
                if end == "stop":
                    await self.api("start")
                self.assertIsNone(await self.workspace_link_state())
                self.assertEqual((await self.client.head(url, headers=headers)).status_code, 404)
                await self.api("approve", request_id=request_id, confirm=ticket, status=409)
                self.assertFalse((self.root / "unapproved.txt").exists())

    async def test_workspace_duration_validation_and_defaults(self):
        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
        for params, seconds in [({}, 900), ({"duration": 1}, 60), ({"duration": 43_200}, 2_592_000)]:
            issued = await self.api("workspace-link", confirm=names)
            auth = {"nonce": issued["nonce"], "confirm": names}
            await self.api("workspace-approve", duration="until_stop", status=409, **auth)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            await self.link_client(url, headers)()
            before = await self.workspace_link_state()
            if not params:
                for invalid in (0, -1, 43_201, None, 1.5, True, False, "1", "forever", {}, []):
                    await self.api("workspace-approve", duration=invalid, status=409, **auth)
                self.assertEqual(await self.workspace_link_state(), before)
            now = before["expires"] - 1
            with patch("gateway.course_link.time", return_value=now):
                await self.api("workspace-approve", **params, **auth)
                self.assertEqual((await self.workspace_link_state())["expires"], now + seconds)
            await self.api("workspace-revoke", nonce=issued["nonce"])

    async def test_custom_workspace_duration_starts_on_approval(self):
        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        with patch("gateway.course_link.time", return_value=2_000_000_000):
            issued = await self.api("workspace-link", confirm=names)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
        post = self.link_client(url, headers)
        params = {"nonce": issued["nonce"], "confirm": names}
        with patch("gateway.course_link.time", return_value=2_000_000_800):
            await post()
            link = await self.workspace_link_state()
            self.assertEqual(link["expires"], 2_000_000_900)
            await self.api("workspace-approve", duration=73, **params)
            active = await self.workspace_link_state()
            self.assertEqual(active["expires"], 2_000_005_180)
            await self.api("workspace-approve", duration=90, status=409, **params)
        with patch("gateway.course_link.time", return_value=2_000_005_179):
            self.assertIn("hello", (await post("read_text", path="hello.txt"))["content"][0]["text"])
        with patch("gateway.course_link.time", return_value=2_000_005_180):
            self.assertEqual((await self.client.head(url, headers=headers)).status_code, 404)

    async def test_workspace_link_read_only_expiry_and_permission_change(self):
        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        h = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
        for mode in ("timeout", "oauth", "permissions"):
            if mode == "permissions":
                await self.api("private")
                await self.api("public", confirm=names)
            issued = await self.api("workspace-link", confirm=names)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            listed = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
            res = await self.client.post(url, headers=h, json=listed)
            self.assertEqual([v["name"] for v in res.json()["result"]["tools"]], list(READ))
            await self.api("workspace-approve", nonce=issued["nonce"], confirm=names)
            call = {
                **listed,
                "method": "tools/call",
                "params": {"name": "write_text", "arguments": {"path": "new.txt", "text": "x"}},
            }
            self.assertTrue((await self.client.post(url, headers=h, json=call)).json()["result"]["isError"])
            self.assertFalse(self.backend.workspace.pending)
            if mode == "timeout":
                end = self.backend.info()["workspace_link"]["expires"]
                with patch("gateway.course_link.time", return_value=end):
                    self.assertEqual((await self.client.head(url, headers=h)).status_code, 404)
            elif mode == "oauth":
                self.backend.grant.issue("test")
                await self.api("workspace-link", confirm=names, status=409)
            else:
                await self.api("tools", allowed=["list_directory"])
            self.assertEqual((await self.client.head(url, headers=h)).status_code, 404)
            self.assertIsNone(self.backend.info()["workspace_link"])

    async def test_approval_deadline_local_and_oauth(self):
        await self.setup_folder()
        await self.api("public", confirm=await self.rpc())
        key = self.backend.grant.issue("test-client").access_token
        end = self.backend.grant.access.expires_at
        with patch("gateway.workspace.time", return_value=end - 60):
            local = await self.rpc("write_text", path="local.txt", text="local")
            public = await self.rpc("write_text", key=key, public=True, path="public.txt", text="public")
        self.assertEqual(local["expires"], end - 60 + 600)
        self.assertEqual(public["expires"], end)
        await self.api("private")
        await self.api("review", request_id=public["request_id"], status=409)
        await self.decide(local["request_id"])
        self.assertEqual((self.root / "local.txt").read_bytes(), b"local")
        self.assertFalse((self.root / "public.txt").exists())

    async def test_public_grant_and_local_approval_boundary(self):
        await self.setup_folder()
        await self.api("public", confirm=await self.rpc())
        key = self.backend.grant.issue("test-client").access_token
        await self.rpc(key=key, status=401)
        k = await self.request(public=True, key=key, path="new", text="private")
        await self.rpc("request_status", request_id=k, error=True)
        for url in [self.local, self.edge]:
            r = await self.client.post(
                url + "/api/approve",
                headers={"Host": "gateway.example.ts.net:8443", "Authorization": "Bearer " + key},
                json={"request_id": k},
            )
            self.assertGreaterEqual(r.status_code, 400)
        r = await self.client.post(
            self.panel + "/api/approve", headers={"Authorization": "Bearer " + key}, json={"request_id": k}
        )
        self.assertEqual(r.status_code, 401)
        await self.api("private")
        await self.api("review", request_id=k, status=409)
        self.assertFalse((self.root / "new").exists())

    async def test_test_task_is_explicit_and_fixed(self):
        await self.setup_folder()
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_local.py").write_text(
            "import pathlib,unittest\nclass A(unittest.TestCase):\n def test_hi(self): pathlib.Path('ran').write_text('done')\n"
        )
        await self.rpc("request_tests", command="custom", error=True)
        k = (await self.rpc("request_tests"))["request_id"]
        self.assertFalse((self.root / "ran").exists())
        self.assertIn("unittest discover -s tests", (await self.api("review", request_id=k))["diff"])
        self.assertEqual(await self.decide(k), {"status": "completed", "exit_code": 0})
        self.assertTrue((self.root / "ran").exists())
        self.assertFalse(self.backend.workspace.journal.entries)

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_workspace_link(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from playwright.async_api import async_playwright, expect

        await self.setup_folder()
        await self.api("public", confirm=await self.rpc())
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 374, "height": 812})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(8500)
            await page.add_init_script(
                "Object.defineProperty(navigator,'clipboard',{value:{writeText:async()=>{throw Error()}}})"
            )
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_service(page)
            await page.get_by_text("兼容连接", exact=True).click()
            start = page.get_by_role("button", name="生成普通临时地址")
            await start.click()
            await page.locator("#confirm").click()
            await expect(page.locator("#dialog")).to_contain_text("自动复制失败")
            await page.locator("#reveal-address").click()
            address = await page.locator("#course-address").input_value()
            key = address.rsplit("/", 1)[1]
            self.assertTrue(self.backend.grant.workspace_link.matches(key))
            self.assertNotIn(key, await page.content())
            await expect(page.locator("#link-approve")).to_be_hidden()
            self.assertTrue(
                await page.evaluate(
                    'document.querySelector("dialog").scrollWidth <= document.querySelector("dialog").clientWidth'
                )
            )
            h = {"Host": "gateway.example.ts.net:8443"}
            url = self.edge + "/session/" + key
            async with (
                httpx.AsyncClient(headers=h, trust_env=False) as client,
                streamable_http_client(url, http_client=client) as streams,
                ClientSession(*streams[:2]) as session,
            ):
                await session.initialize()
                self.assertEqual(len((await session.list_tools()).tools), 11)
                self.assertTrue((await session.call_tool("list_directory", {})).isError)
                await page.locator("#link-approve").click()
                await expect(page.locator("#dialog")).to_contain_text(str(self.root))
                await expect(page.locator("#course-address")).to_have_count(0)
                await page.locator("#confirm").click()
                await expect(page.locator(".course")).to_contain_text("已允许访问")
                self.assertFalse((await session.call_tool("list_directory", {})).isError)
                self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            await page.locator("[data-op=workspace-revoke]").click()
            await page.get_by_text("兼容连接", exact=True).click()
            await expect(start).to_be_visible()
            self.assertEqual((await self.client.head(url, headers=h)).status_code, 404)
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_workspace_main_readonly(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        original_allowed = list(self.backend.spec.allowed_tools)
        self.assertEqual(self.backend.info()["workspace_link_tools"], names)
        self.assertEqual(self.backend.info()["workspace_hybrid_link_tools"], [])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 375, "height": 812})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_service(page)
            start = page.get_by_role("button", name="生成连接地址", exact=True)
            await expect(start).to_be_enabled()
            await expect(page.locator(".course")).to_contain_text("只读")
            await expect(page.locator(".course")).not_to_contain_text("需先开启")
            async with page.expect_response("**/api/workspace-link") as pending:
                await start.click()
                await expect(page.locator("#dialog")).to_contain_text("只读")
                await page.locator("#confirm").click()
            response = await pending.value
            issued = await response.json()
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "standard")
            self.assertEqual(payload["confirm"], names)
            self.assertNotIn("advanced", payload)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
            post = self.link_client(url, headers)
            self.assertEqual([tool["name"] for tool in (await post())["tools"]], names)
            await page.locator("#link-approve").click()
            await expect(page.locator("#access-form")).to_contain_text("只读普通连接")
            await expect(page.locator("#access-form")).not_to_contain_text("修改仍需逐条审批")
            await expect(page.locator("#service-sections")).not_to_have_attribute("inert", "")
            async with page.expect_response("**/api/workspace-approve") as pending:
                await page.locator("#confirm").click()
            response = await pending.value
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "standard")
            self.assertEqual(payload["confirm"], names)
            self.assertNotIn("advanced", payload)
            self.assertFalse((await post("read_text", path="hello.txt")).get("isError"))
            for tool in ("write_text", "edit_text", "draft_status"):
                self.assertTrue((await post(tool, path="hello.txt"))["isError"])
            self.assertEqual(self.file.read_bytes(), b"hello\r\n")
            self.assertEqual(self.backend.spec.allowed_tools, original_allowed)
            self.assertEqual(await self.rpc(), names)
            await expect(page.locator(".course")).to_contain_text("只读普通连接")
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_workspace_main_partial_standard(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        await self.api("tools", allowed=["read_text", "edit_text"])
        names = await self.rpc()
        await self.api("public", confirm=names)
        original_allowed = list(self.backend.spec.allowed_tools)
        self.assertEqual(self.backend.info()["workspace_link_tools"], names)
        self.assertEqual(self.backend.info()["workspace_hybrid_link_tools"], [])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 375, "height": 812})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_service(page)
            start = page.get_by_role("button", name="生成连接地址", exact=True)
            await expect(start).to_be_enabled()
            await expect(page.locator(".course")).to_contain_text("普通模式")
            await expect(page.locator(".course")).to_contain_text("逐条审批")
            async with page.expect_response("**/api/workspace-link") as pending:
                await start.click()
                await expect(page.locator("#dialog")).to_contain_text("逐条审批")
                await page.locator("#confirm").click()
            response = await pending.value
            issued = await response.json()
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "standard")
            self.assertEqual(payload["confirm"], names)
            self.assertNotIn("advanced", payload)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
            post = self.link_client(url, headers)
            self.assertEqual([tool["name"] for tool in (await post())["tools"]], names)
            await page.locator("#link-approve").click()
            await expect(page.locator("#access-form")).to_contain_text("普通模式")
            await expect(page.locator("#access-form")).to_contain_text("逐条审批")
            await expect(page.locator("#service-sections")).not_to_have_attribute("inert", "")
            async with page.expect_response("**/api/workspace-approve") as pending:
                await page.locator("#confirm").click()
            response = await pending.value
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "standard")
            self.assertEqual(payload["confirm"], names)
            self.assertTrue(self.backend.grant.workspace_link.continuous)
            edit = asyncio.create_task(post("edit_text", path="hello.txt", find="hello", replacement="partial"))
            async with asyncio.timeout(4):
                while not self.backend.workspace.pending:
                    await asyncio.sleep(.04)
            self.assertFalse(edit.done())
            request_id = next(iter(self.backend.workspace.pending))
            self.assertEqual(self.file.read_bytes(), b"hello\r\n")
            self.assertTrue((await post("write_text", path="new.txt", text="blocked"))["isError"])
            self.assertTrue((await post("draft_status"))["isError"])
            self.assertFalse((self.root / "new.txt").exists())
            self.assertEqual(self.backend.spec.allowed_tools, original_allowed)
            self.assertEqual(await self.rpc(), names)
            await self.api("reject", request_id=request_id)
            edited = await asyncio.wait_for(edit, 3)
            self.assertFalse(edited.get("isError"), edited)
            self.assertEqual(json.loads(edited["content"][0]["text"])["status"], "rejected")
            self.assertEqual(self.file.read_bytes(), b"hello\r\n")
            await expect(page.locator("[data-op=draft-preview]")).to_have_count(0)
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_waiting_workspace_link_restores_selection(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 375, "height": 812})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            workspace_row = await self.expand_service(page)
            async with page.expect_response("**/api/workspace-link") as pending:
                await page.get_by_role("button", name="生成连接地址", exact=True).click()
                await page.locator("#confirm").click()
            issued = await (await pending.value).json()
            key = issued["value"].rsplit("/", 1)[1]
            url = self.edge + "/session/" + key
            headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
            init = {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "PRIVATE_SELECTION", "version": "1"},
                },
            }
            self.assertEqual((await self.client.post(url, headers=headers, json=init)).status_code, 200)
            await expect(page.locator("#course-progress")).to_contain_text("已收到初始化请求")
            self.assertFalse(self.backend.grant.workspace_link.seen)
            await page.get_by_role("button", name="完成", exact=True).click()
            await expect(page.locator("#course-address")).to_have_count(0)

            await page.reload()
            workspace_row = page.locator(f'#overview-pane article[data-sid="{self.sid}"]')
            demo_row = page.locator('#overview-pane article[data-sid="demo"]')
            await expect(workspace_row.locator(".name")).to_contain_text(self.root.name)
            await expect(workspace_row.locator("button.row")).to_have_attribute("aria-expanded", "true")
            await expect(demo_row.locator("button.row")).to_have_attribute("aria-expanded", "false")
            await expect(page.locator(".course .connection-progress")).to_contain_text("正在等待读取工具清单")
            await expect(page.locator(".course .connection-progress")).to_contain_text("若长时间没有变化")
            self.assertNotIn(key, await page.content())
            stored = await page.evaluate("JSON.stringify({local: localStorage, session: sessionStorage})")
            self.assertNotIn(key, stored)
            self.assertNotIn("PRIVATE_SELECTION", await page.content())

            await demo_row.locator("button.row").click()
            await expect(demo_row.locator("button.row")).to_have_attribute("aria-expanded", "true")
            await expect(page.locator("#overview-pane main h1")).to_have_text("连接总览")
            await expect(page.locator("#service-sections")).to_have_attribute("data-sid", "demo")
            async with page.expect_response("**/api/state") as polled:
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            await polled.value
            await expect(page.locator("#overview-pane main h1")).to_have_text("连接总览")
            await expect(demo_row.locator("button.row")).to_have_attribute("aria-expanded", "true")
            await expect(workspace_row.locator("button.row")).to_have_attribute("aria-expanded", "false")
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_workspace_main_legacy_and_guidance(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        await self.api("tools", allowed=["read_text", "write_text", "edit_text"])
        names = await self.rpc()
        await self.api("public", confirm=names)
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 375, "height": 812})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)

            async def old_backend_state(route):
                response = await route.fetch()
                data = await response.json()
                for server in data["servers"]:
                    if server["id"] == self.sid:
                        server.pop("workspace_hybrid_link_tools", None)
                        for name in ("workspace_link", "course_link"):
                            if server.get(name):
                                server[name].pop("progress", None)
                                server[name].pop("last_error", None)
                await route.fulfill(response=response, body=json.dumps(data))

            await page.route("**/api/state", old_backend_state)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_service(page)
            start = page.get_by_role("button", name="生成连接地址", exact=True)
            await expect(start).to_be_enabled()
            await expect(page.locator(".course")).to_contain_text("重启网关")
            await expect(page.locator(".course")).to_contain_text("普通模式")
            async with page.expect_response("**/api/workspace-link") as pending:
                await start.click()
                await expect(page.locator("#dialog")).to_contain_text("当前后台未提供统一草稿清单")
                await page.locator("#confirm").click()
            response = await pending.value
            issued = await response.json()
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "standard")
            self.assertEqual(payload["confirm"], names)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
            post = self.link_client(url, headers)
            self.assertEqual([tool["name"] for tool in (await post())["tools"]], names)
            await expect(page.locator("#service-sections")).not_to_have_attribute("inert", "")
            await page.locator("#link-approve").click()
            await expect(page.locator("#access-form")).to_be_visible()
            await expect(page.locator("#service-sections")).not_to_have_attribute("inert", "")
            async with page.expect_response("**/api/workspace-approve") as pending:
                await page.locator("#confirm").click()
            response = await pending.value
            self.assertEqual(response.status, 200)
            self.assertEqual(response.request.post_data_json["mode"], "standard")
            self.assertEqual(response.request.post_data_json["confirm"], names)
            await expect(page.locator(".course")).to_contain_text("已允许访问")
            self.assertFalse((await post("read_text", path="hello.txt")).get("isError"))
            self.assertTrue((await post("draft_status"))["isError"])
            await self.api("workspace-revoke", nonce=issued["nonce"])
            await page.unroute("**/api/state", old_backend_state)

            self.backend.grant.issue("test-client")
            await page.reload()
            await self.expand_service(page)
            await expect(page.get_by_role("button", name="生成连接地址", exact=True)).to_have_count(0)
            await expect(page.locator("main")).not_to_contain_text("使用下方推荐的「生成连接地址」")
            await page.get_by_role("button", name="接入指南", exact=True).click()
            await expect(page.locator("#dialog")).to_contain_text("已完成 OAuth 配对")
            await expect(page.locator("#dialog")).not_to_contain_text("推荐使用「生成连接地址」")
            await expect(page.locator("#dialog")).not_to_contain_text("旧普通、基础草稿和批量草稿入口")
            await expect(page.locator("#dialog")).not_to_contain_text("高级兼容连接")
            await page.locator("#dialog [data-op=close]").click()

            await self.api("private")
            await page.reload()
            await self.expand_service(page)
            await page.get_by_role("button", name="接入指南", exact=True).click()
            await expect(page.locator("#dialog")).to_contain_text("开启公网访问")
            await expect(page.locator("#dialog")).not_to_contain_text("推荐使用「生成连接地址」")
            await expect(page.locator("#dialog")).not_to_contain_text("高级兼容连接")
            await expect(page.locator("#dialog")).not_to_contain_text("手动配置 OAuth")
            await page.locator("#dialog [data-op=close]").click()

            await self.api("tools", allowed=["request_tests"])
            names = await self.rpc()
            await self.api("public", confirm=names)
            await page.reload()
            await self.expand_service(page)
            await expect(page.get_by_role("button", name="生成连接地址", exact=True)).to_have_count(0)
            await expect(page.locator("main")).not_to_contain_text("使用下方推荐的「生成连接地址」")
            await expect(page.locator("main")).not_to_contain_text("可以生成连接地址")
            await page.get_by_role("button", name="接入指南", exact=True).click()
            await expect(page.locator("#dialog")).to_contain_text("没有可用于临时地址的工具")
            await expect(page.locator("#dialog")).to_contain_text("高级兼容连接")
            await expect(page.locator("#dialog")).not_to_contain_text("推荐使用「生成连接地址」")
            await expect(page.locator("#dialog")).not_to_contain_text("旧普通、基础草稿和批量草稿入口")
            await page.locator("#dialog [data-op=close]").click()
            await page.get_by_text("高级兼容连接", exact=True).click()
            await expect(page.locator("details[open]")).not_to_contain_text("推荐使用上方")
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_hybrid_text_only_wording(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        await self.api("tools", allowed=["read_text", "write_text", "edit_text"])
        names = await self.rpc()
        await self.api("public", confirm=names)
        expected = self.backend.workspace_link_tools(hybrid=True)
        self.assertEqual(expected, ["read_text", "write_text", "edit_text", "draft_status", "draft_batch"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 375, "height": 812})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)

            async def check_text_only(locator):
                await expect(locator).to_contain_text("文本修改可回读")
                await expect(locator).to_contain_text("预览后整组写入")
                await expect(locator).to_contain_text("授权结束丢弃未应用草稿")
                for text in ("目录", "搜索", "属性", "移动", "删除", "逐条审批"):
                    await expect(locator).not_to_contain_text(text)

            await page.goto(self.panel + "/#" + ticket)
            row = await self.expand_service(page)
            await check_text_only(page.locator(".course .connection-behavior"))
            await expect(row.locator("button.row")).to_contain_text("要求审核")
            await expect(row.locator("#write-tools summary")).to_contain_text("2 / 6 已启用")
            details = page.locator(".course .connection-tools")
            await expect(details).not_to_have_attribute("open", "")
            await details.locator("summary").click()
            await expect(details.locator("code")).to_have_text("、".join(expected))
            await details.locator("summary").click()
            await page.get_by_role("button", name="接入指南", exact=True).click()
            await check_text_only(page.locator("#dialog .workspace-guide"))
            await page.locator("#dialog [data-op=close]").click()
            await page.get_by_text("高级兼容连接", exact=True).click()
            await expect(page.locator("details[open]")).to_contain_text("推荐使用上方「生成连接地址」")
            await page.get_by_text("高级兼容连接", exact=True).click()

            start = page.get_by_role("button", name="生成连接地址", exact=True)
            async with page.expect_response("**/api/workspace-link") as pending:
                await start.click()
                await check_text_only(page.locator("#dialog"))
                await page.locator("#confirm").click()
            response = await pending.value
            issued = await response.json()
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "hybrid")
            self.assertEqual(payload["confirm"], expected)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
            post = self.link_client(url, headers)
            self.assertEqual([tool["name"] for tool in (await post())["tools"]], expected)
            await expect(page.locator("#service-sections")).not_to_have_attribute("inert", "")
            await page.locator("#link-approve").click()
            await check_text_only(page.locator("#access-form"))
            await expect(page.locator("#access-form > code").last).to_have_text("、".join(expected))
            await expect(page.locator("#service-sections")).not_to_have_attribute("inert", "")
            async with page.expect_response("**/api/workspace-approve") as pending:
                await page.locator("#confirm").click()
            response = await pending.value
            self.assertEqual(response.status, 200)
            self.assertEqual(response.request.post_data_json["mode"], "hybrid")
            self.assertEqual(response.request.post_data_json["confirm"], expected)
            await check_text_only(page.locator(".course .connection-behavior"))
            await expect(page.locator(".course .connection-tools summary")).to_contain_text("5 个工具")
            await page.get_by_role("button", name="接入指南", exact=True).click()
            await expect(page.locator("#dialog")).to_contain_text("已有工作区临时连接")
            await expect(page.locator("#dialog")).not_to_contain_text("推荐使用「生成连接地址」")
            await page.locator("#dialog [data-op=close]").click()

            await self.api("tools", allowed=["list_directory", "read_text", "write_text", "edit_text"])
            await self.api("public", confirm=await self.rpc())
            await page.reload()
            await self.expand_service(page)
            await expect(page.locator(".course .connection-behavior")).to_have_text(
                "统一模式：文本修改可回读，本机预览后整组写入，授权结束丢弃未应用草稿；目录直接查磁盘。"
            )
            await self.api("tools", allowed=["read_text", "write_text", "edit_text", "make_directory"])
            await self.api("public", confirm=await self.rpc())
            await page.reload()
            await self.expand_service(page)
            await expect(page.locator(".course .connection-behavior")).to_have_text(
                "统一模式：文本修改可回读，本机预览后整组写入，授权结束丢弃未应用草稿；普通文件操作逐条审批。"
            )
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_hybrid_workspace_link(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder()
        await self.api("public", confirm=await self.rpc())
        expected = self.backend.workspace_link_tools(hybrid=True)
        self.assertEqual(len(expected), 13)
        self.assertNotIn("request_tests", expected)
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            row = await self.expand_service(page)
            start = page.get_by_role("button", name="生成连接地址", exact=True)
            await expect(start).to_be_enabled()
            await expect(page.locator(".course .connection-behavior")).to_contain_text("目录、搜索、属性直接查磁盘")
            await expect(page.locator(".course .connection-behavior")).to_contain_text("普通文件操作逐条审批")
            await expect(row.locator("#write-tools summary")).to_contain_text("6 / 6 已启用")
            await expect(row.locator("button.row")).to_contain_text("要求审核")
            await expect(row.get_by_role("button", name="生成连接地址", exact=True)).to_have_count(1)
            await expect(page.locator("[data-op=workspace-link]")).to_be_hidden()
            await expect(page.locator("[data-op=workspace-draft-link]")).to_be_hidden()
            await expect(page.locator("[data-op=workspace-advanced-draft-link]")).to_be_hidden()
            await expect(page.locator("[data-op=remote]")).to_be_hidden()
            await expect(page.locator("[data-op=pair]")).to_be_hidden()
            await expect(page.get_by_text("兼容连接", exact=True)).to_be_visible()
            await expect(page.get_by_text("高级兼容连接", exact=True)).to_be_visible()

            async with page.expect_response("**/api/workspace-link") as pending:
                await start.click()
                await page.locator("#confirm").click()
            response = await pending.value
            issued = await response.json()
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "hybrid")
            self.assertEqual(payload["confirm"], expected)
            self.assertNotIn("advanced", payload)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
            post = self.link_client(url, headers)
            listed = await post()
            self.assertEqual([tool["name"] for tool in listed["tools"]], expected)
            await expect(page.locator("#link-approve")).to_be_visible()
            await page.locator("#link-approve").click()
            await expect(page.locator("#access-form")).to_contain_text("统一模式")
            async with page.expect_response("**/api/workspace-approve") as pending:
                await page.locator("#confirm").click()
            response = await pending.value
            payload = response.request.post_data_json
            self.assertEqual(payload["mode"], "hybrid")
            self.assertEqual(payload["confirm"], expected)
            self.assertEqual(payload["duration"], 15)
            self.assertNotIn("advanced", payload)
            await expect(page.locator(".course")).to_contain_text("13 个工具")
            await expect(page.locator(".course .connection-behavior")).to_contain_text("目录、搜索、属性直接查磁盘")
            await expect(page.locator(".course .connection-behavior")).to_contain_text("普通文件操作逐条审批")

            drafted = await post("write_text", path="hello.txt", text="hybrid browser", expected_revision=0)
            self.assertFalse(drafted.get("isError"), drafted)
            self.assertEqual(json.loads(drafted["content"][0]["text"])["revision"], 1)
            ordinary = asyncio.create_task(post("make_directory", path="needs-approval"))
            async with asyncio.timeout(4):
                while not self.backend.workspace.pending:
                    await asyncio.sleep(.04)
            self.assertFalse(ordinary.done())
            request_id = next(iter(self.backend.workspace.pending))
            self.assertEqual(self.file.read_bytes(), b"hello\r\n")
            self.assertFalse((self.root / "needs-approval").exists())
            await expect(page.locator("[data-op=draft-preview]")).to_contain_text("1 个文件")
            await page.locator("[data-op=draft-preview]").click()
            await expect(page.locator("#draft-files")).to_contain_text("hybrid browser")
            await page.get_by_role("button", name="关闭并保留草稿").click()
            await page.locator("[data-op=workspace-revoke]").click()
            await page.locator("#confirm").click()
            await expect(start).to_be_visible()
            await expect(page.locator("[data-op=workspace-link]")).to_be_hidden()
            await self.api("review", request_id=request_id, status=409)
            self.assertTrue((await asyncio.wait_for(ordinary, 3))["isError"])
            self.assertEqual(self.file.read_bytes(), b"hello\r\n")
            self.assertFalse((self.root / "needs-approval").exists())
            self.assertEqual((await self.client.head(url, headers=headers)).status_code, 404)
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_workspace_durations(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        names = await self.rpc()
        await self.api("public", confirm=names)
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(5000)
            for mode in ("custom", "until_stop"):
                issued = await self.api("workspace-link", confirm=names)
                url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
                headers = {"Host": "gateway.example.ts.net:8443", "Accept": "application/json, text/event-stream"}
                await self.link_client(url, headers)()
                if mode == "custom":
                    await page.goto(self.panel + "/#" + ticket)
                else:
                    await page.reload()
                await self.expand_service(page)
                await page.locator("[data-op=workspace-approve]").click()
                choice = page.get_by_role("combobox", name="访问时长")
                await expect(choice).to_have_value("15")
                await choice.select_option(mode)
                confirm = page.locator("#confirm")
                if mode == "custom":
                    minutes = page.get_by_role("spinbutton", name="自定义分钟数")
                    for invalid in ("", "0", "1.5", "43201"):
                        await minutes.fill(invalid)
                        await expect(confirm).to_be_disabled()
                    await minutes.fill("73")
                    await expect(confirm).to_be_enabled()
                else:
                    await expect(page.locator("#dialog")).to_contain_text("关闭网页不会")
                    await expect(confirm).to_contain_text("服务停止")
                self.assertTrue(await page.locator("#dialog").evaluate("el => el.scrollWidth <= el.clientWidth"))
                approved_at = int(time())
                await confirm.click()
                await expect(page.locator(".course")).to_contain_text("已允许访问")
                link = await self.workspace_link_state()
                if mode == "custom":
                    self.assertTrue(approved_at + 4380 <= link["expires"] <= int(time()) + 4380)
                else:
                    self.assertIsNone(link["expires"])
                    await page.reload()
                    await self.expand_service(page)
                    await expect(page.locator(".course")).to_contain_text("直到服务停止")
                    await expect(page.locator(".course")).not_to_contain_text("1970")
                await page.locator("[data-op=workspace-revoke]").click()
                await page.get_by_text("兼容连接", exact=True).click()
                await expect(page.locator("[data-op=workspace-link]")).to_be_visible()
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_browser_partial_workspace_edits(self):
        from playwright.async_api import async_playwright, expect

        await self.setup_folder(False)
        await self.api("tools", allowed=["read_text", "edit_text"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(8000)
            await page.goto(self.panel + "/#" + ticket)
            row = await self.expand_service(page)
            await page.locator("#read-tools > summary").click()
            group = page.get_by_role("switch", name="允许申请修改", exact=True)
            await expect(group).to_be_checked()
            write_tools = row.locator("#write-tools")
            await expect(write_tools.locator("summary")).to_contain_text("1 / 6 已启用")
            await write_tools.locator("summary").click()
            edit = write_tools.locator(".workspace-tool").filter(has_text="edit_text").get_by_role("button")
            write = write_tools.locator(".workspace-tool").filter(has_text="write_text").get_by_role("button")
            trash = write_tools.locator(".workspace-tool").filter(has_text="trash_file").get_by_role("button")
            await expect(edit).to_have_attribute("aria-pressed", "true")
            await expect(write).to_have_attribute("aria-pressed", "false")
            await expect(trash).to_have_attribute("aria-pressed", "false")
            await self.rpc("trash_file", path="hello.txt", error=True)
            await write.click()
            await expect(page.get_by_role("dialog")).to_contain_text("写入文件")
            await page.locator("#confirm").click()
            await expect(write_tools.locator("summary")).to_contain_text("2 / 6 已启用")
            await expect(write).to_have_attribute("aria-pressed", "true")
            self.assertEqual(await self.rpc(), ["read_text", "request_status", "write_text", "edit_text"])
            self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            await group.click()
            await expect(group).not_to_be_checked()
            self.assertEqual(await self.rpc(), ["read_text"])
            await expect(edit).to_have_attribute("aria-pressed", "false")
            await edit.click()
            await page.locator("#confirm").click()
            await expect(group).to_be_checked()
            await expect(edit).to_have_attribute("aria-pressed", "true")
            self.assertEqual(await self.rpc(), ["read_text", "request_status", "edit_text"])
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_browser_workspace(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 1320, "height": 930})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(10000)
            await page.goto(self.panel + "/#" + ticket)
            root = page.locator("#overview-pane")
            await root.get_by_role("button", name="添加服务", exact=True).click()
            await root.get_by_role("button", name="添加本地目录", exact=True).click()
            with patch("gateway.http.pick_directory", return_value=str(self.root)):
                await page.locator("[data-op=pick-folder]").click()
                await expect(page.locator("#folder-path")).to_have_value(str(self.root))
            await page.locator("#folder-title").fill("文档示例")
            await page.locator("[data-op=add-folder]").click()
            row = root.locator("article").filter(has_text="文档示例")
            await expect(row).to_be_visible()
            self.sid = await row.get_attribute("data-sid")
            await expect(row.locator("button.row")).to_have_attribute("aria-expanded", "true")
            await expect(page.locator("#overview-pane main h1")).to_have_text("本地工作区")
            await expect(page.locator("#service-sections")).to_have_attribute("data-sid", self.sid)
            await expect(row.locator(".amount")).to_contain_text("4 / 21")
            await page.locator("#read-tools > summary").click()
            await page.get_by_role("switch", name="允许申请修改").click()
            await page.locator("#confirm").click()
            await expect(row.locator(".amount")).to_contain_text("11 / 21")
            text = "<script>window.leak=true</script>\n这里是修改后的内容。\n"
            await self.request(path="hello.txt", text=text)
            await expect(page.locator(".pending")).to_be_visible()

            async def screenshot(name):
                if os.getenv("GATEWAY_SCREENSHOTS") == "1":
                    await page.screenshot(path=str(ROOT / ".tmp" / f"ws-{name}.png"), full_page=True)

            await screenshot("desktop")
            await page.locator("[data-op=review]").click()
            await expect(page.locator("#file-diff")).to_contain_text("<script>")
            self.assertEqual(await page.locator("#file-diff script").count(), 0)
            await screenshot("diff")
            await page.set_viewport_size({"width": 360, "height": 780})
            self.assertTrue(
                await page.evaluate(
                    'document.body.scrollWidth <= innerWidth && document.querySelector("dialog").scrollWidth <= document.querySelector("dialog").clientWidth'
                )
            )
            await page.locator("#approve").click()
            await page.locator("#file-history > summary").click()
            await expect(page.locator("#file-history [data-op=history-preview]")).to_be_visible()
            self.assertEqual(self.file.read_text("utf8"), text)
            await screenshot("narrow")
            await page.locator("[data-op=history-preview]").click()
            await expect(page.locator("#approve")).to_have_text("确认恢复")
            await page.locator("#approve").click()
            await expect(page.locator("[data-op=history-preview]")).to_have_count(2)
            self.assertEqual(self.file.read_bytes(), b"hello\r\n")
            tests_switch = page.get_by_role("switch", name="允许申请运行测试")
            if not await tests_switch.is_visible():
                await page.locator("#read-tools > summary").click()
            await tests_switch.click()
            await expect(page.get_by_role("dialog")).to_contain_text("工作区外")
            await page.locator("#dialog [data-op=close]").first.click()
            await row.get_by_role("button", name="停止", exact=True).click()
            await expect(row.locator(".status")).to_have_text("已停止")
            remove = page.locator("#local-tools [data-op=remove]")
            if not await remove.is_visible():
                await page.locator("#local-tools > summary").click()
            await remove.click()
            await page.locator("#confirm").click()
            await expect(root.locator(f'article[data-sid="{self.sid}"]')).to_have_count(0)
            self.assertFalse(errors, errors)
            await browser.close()

    async def test_queue_limit_and_one_time_review(self):
        await self.setup_folder()
        keys = [await self.request(path=f"{i}.txt", text="test") for i in range(8)]
        await self.rpc("write_text", path="new", text="a", error=True)
        first = keys[0]
        ticket = (await self.api("review", request_id=first))["confirm"]
        self.backend.workspace.reviews[first] = (ticket, 0)
        await self.api("approve", request_id=first, confirm=ticket, status=409)
        await self.api("approve", request_id=keys[1], confirm=ticket, status=409)
        await self.decide(first)
        self.assertTrue((self.root / "0.txt").is_file())
        self.assertFalse((self.root / "1.txt").exists())
        await self.request(path="new", text="b")

    async def test_workspace_separation_and_permission_groups(self):
        await self.setup_folder()
        k = await self.request()
        initial = self.sid
        second = temp(self)
        self.sid = (await self.api("add-folder", path=str(second)))["id"]
        await self.api("tools", allowed=["request_tests"])
        self.assertEqual(await self.rpc(), ["request_status", "request_tests"])
        await self.api("review", request_id=k, status=409)
        await self.rpc("request_status", request_id=k, error=True)
        await self.api("tools", allowed=["request_status", "read_text"])
        self.assertEqual(await self.rpc(), ["read_text"])
        await self.rpc("read_text", path=self.file.name, error=True)
        await self.api("tools", allowed=["write_text"])
        own = await self.request()
        await self.decide(own)
        await self.api("history-preview", sid=initial, request_id=own, status=409)
        self.assertEqual(self.file.read_bytes(), b"hello\r\n")
        self.assertEqual((second / self.file.name).read_text(), "PRIVATE_CONTENT")

    async def test_copy_and_nonempty_folder_conflicts(self):
        await self.setup_folder()
        k = await self.request("copy_file", path="hello.txt", destination="new")
        self.file.write_text("new content")
        await self.decide(k, status=409)
        self.assertFalse((self.root / "new").exists())
        k = await self.request("make_directory", path="assets")
        await self.decide(k)
        added = self.root / "assets/local.txt"
        added.write_text("keep this")
        await self.decide(k, undo=True, status=409)
        self.assertEqual(added.read_text(), "keep this")

    async def test_history_retention_and_undo_ticket(self):
        await self.setup_folder()
        keys = []
        for i in range(21):
            keys.append(await self.request(path="hello.txt", text=str(i)))
            await self.decide(keys[-1])
        await self.api("restart")
        self.assertEqual(len(self.backend.workspace.info()["history"]), 20)
        await self.api("history-preview", request_id=keys[0], status=409)
        k = keys[-1]
        ticket = (await self.api("history-preview", request_id=k))["confirm"]
        await self.api("undo", request_id=k, confirm=ticket)
        await self.api("undo", request_id=k, confirm=ticket, status=409)
        self.assertEqual(self.file.read_text(), "19")
