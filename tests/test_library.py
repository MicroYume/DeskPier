"""Real loopback integration for shared MCP/Skill routes and workspace overrides."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import httpx

from gateway.config import ROOT, Store
from gateway.runtime import Hub, caller
from gateway.server import bind, serve


BASE = "https://gateway.example.ts.net:8443"
HOST = BASE.removeprefix("https://")
SKILL_ALPHA = """---
name: alpha-skill
description: 仅公开阿尔法说明
---
# 私密阿尔法指令
PRIVATE_ALPHA_SKILL_BODY
"""
SKILL_BETA = """---
name: beta-skill
description: 仅公开贝塔说明
---
# 私密贝塔指令
PRIVATE_BETA_SKILL_BODY
"""


def temporary(case, *, outside=False):
    if outside:
        parent = ROOT.parent
    else:
        parent = ROOT / ".tmp"
        parent.mkdir(exist_ok=True)
    folder = tempfile.TemporaryDirectory(prefix="gateway-library-", dir=parent)
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


@unittest.skipUnless(os.name == "nt", "Windows workspaces and DPAPI")
class LibraryLoopbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        storage = temporary(self)
        self.store = Store(storage / "servers.json", storage / "unused-codex.toml")
        self.store.settings.servers["demo"].enabled = False
        self.store.settings.servers["second"] = self.store.settings.servers["demo"].model_copy(deep=True)
        self.hub = Hub(self.store, BASE)
        sockets = [bind(0) for _ in range(3)]
        self.local, self.panel, self.edge = [
            f"http://127.0.0.1:{sock.getsockname()[1]}" for sock in sockets
        ]
        ready = asyncio.Event()
        self.server_task = asyncio.create_task(serve(self.hub, sockets, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)

        await asyncio.gather(self.api("start", sid="demo"), self.api("start", sid="second"))
        await asyncio.gather(
            self.api("tools", sid="demo", allowed=["echo"]),
            self.api("tools", sid="second", allowed=["echo"]),
        )

        # The workspace sample is deliberately outside this checkout but still on F:.
        self.workspace_root = temporary(self, outside=True)
        self.assertEqual(self.workspace_root.drive, ROOT.drive)
        self.assertNotIn(ROOT, self.workspace_root.parents)
        (self.workspace_root / "hello.txt").write_bytes(b"hello from isolated workspace\r\n")
        self.workspace = (await self.api("add-folder", sid="", path=str(self.workspace_root)))["id"]
        await self.api(
            "tools", sid=self.workspace, allowed=["read_text", "write_text", "edit_text"]
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.hub.shutdown.set()
        await asyncio.wait_for(self.server_task, 20)

    async def api(self, operation, *, sid="demo", status=200, **params):
        response = await self.client.post(
            self.panel + "/api/" + operation,
            json={"id": sid, **params},
            headers={"Authorization": "Bearer " + self.hub.admin_token},
        )
        self.assertEqual(response.status_code, status, response.text[:500])
        return response.json()

    async def state(self):
        return await self.api("state", sid="")

    async def library(self, action, *, revision=None, status=200, **params):
        if revision is None:
            revision = (await self.state())["library"]["revision"]
        response = await self.client.post(
            self.panel + "/api/library",
            json={"revision": revision, "action": action, **params},
            headers={"Authorization": "Bearer " + self.hub.admin_token},
        )
        self.assertEqual(response.status_code, status, response.text[:500])
        return response.json()

    def server(self, state, sid):
        return next(item for item in state["servers"] if item["id"] == sid)

    async def create_gateway(self):
        before = await self.state()
        self.assertEqual(
            set(before["library"]), {"revision", "gateway", "services", "skills", "overrides"}
        )
        self.assertIs(type(before["library"]["revision"]), int)
        for service in before["library"]["services"]:
            self.assertEqual(
                set(service), {"id", "title", "running", "count", "enabled"}
            )
        self.assertIsNone(before["library"]["gateway"])
        created = await self.library("create")
        gateway = created["id"]
        self.assertTrue(gateway)
        after = await self.state()
        self.assertEqual(after["library"]["gateway"], gateway)
        self.assertEqual(self.server(after, gateway)["state"], "running")
        await self.library("create", status=409)
        unchanged = await self.state()
        self.assertEqual(unchanged["library"]["gateway"], gateway)
        self.assertEqual(sum(item["aggregate"] for item in unchanged["servers"]), 1)
        return gateway

    async def rpc(self, sid, method="tools/list", params=None, *, key=None, url=None, status=200):
        headers = {"Accept": "application/json, text/event-stream"}
        if url is None:
            url = self.local + "/mcp/" + sid
            token = self.hub.backends[sid].local_token if key is None else key
            headers["Authorization"] = "Bearer " + token
        else:
            headers["Host"] = HOST
        response = await self.client.post(
            url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}},
        )
        self.assertEqual(response.status_code, status, response.text[:500])
        if status != 200:
            return response
        payload = response.json()
        self.assertIn("result", payload, payload)
        return payload["result"]

    async def names(self, sid, *, url=None):
        result = await self.rpc(sid, url=url)
        return [item["name"] for item in result["tools"]]

    async def call(self, sid, name, arguments=None, *, url=None, error=None):
        result = await self.rpc(
            sid,
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            url=url,
        )
        if error is not None:
            self.assertEqual(bool(result.get("isError")), error, str(result)[:500])
        return result

    async def enable(self, key, mode="on", workspace=None, **kwargs):
        params = {"key": key, "mode": mode, **kwargs}
        if workspace is not None:
            params["workspace"] = workspace
        await self.library("set", **params)

    def extension(self, state, sid, prefix):
        matches = [
            name for name in self.server(state, sid)["extensions"]
            if name.startswith(prefix) and "echo" in name
        ]
        self.assertEqual(len(matches), 1, matches)
        return matches[0]

    async def issue_link(self, sid, *, mode="standard", approve=True):
        backend = self.hub.backends[sid]
        if not backend.grant:
            await self.api("public", sid=sid, confirm=backend.allowed())
        confirmed = backend.workspace_link_tools(
            draft=mode == "draft", hybrid=mode == "hybrid"
        )
        self.assertTrue(confirmed)
        issued = await self.api("workspace-link", sid=sid, confirm=confirmed, mode=mode)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        self.assertEqual(await self.names(sid, url=url), confirmed)
        if approve:
            await self.api(
                "workspace-approve",
                sid=sid,
                nonce=issued["nonce"],
                confirm=confirmed,
                mode=mode,
                duration=15,
            )
        return issued, url, confirmed

    async def test_aggregate_same_named_stdio_single_service_and_no_files(self):
        gateway = await self.create_gateway()
        state = await self.state()
        aggregate = self.server(state, gateway)
        self.assertEqual(aggregate["tools"], [])
        self.assertEqual(aggregate["allowed"], [])
        self.assertEqual(aggregate["extensions"], [])
        self.assertEqual(await self.names(gateway), [])
        await self.rpc(gateway, key=self.hub.backends["demo"].local_token, status=401)
        for name in ("read_text", "list_directory", "list_skills", "echo"):
            await self.call(gateway, name, {"path": "hello.txt"} if name == "read_text" else {}, error=True)

        await self.enable("mcp:demo")
        state = await self.state()
        demo_alias = self.extension(state, gateway, "mcp_demo__")
        self.assertEqual(await self.names(gateway), [demo_alias])
        await self.enable("mcp:second")
        state = await self.state()
        second_alias = self.extension(state, gateway, "mcp_second__")
        self.assertNotEqual(demo_alias, second_alias)
        self.assertEqual(set(await self.names(gateway)), {demo_alias, second_alias})

        first = await self.call(gateway, demo_alias, {"text": "FROM_DEMO"}, error=False)
        self.assertEqual(first["structuredContent"], {"text": "FROM_DEMO"})
        state = await self.state()
        self.assertEqual(self.server(state, "demo")["call_count"], 1)
        self.assertEqual(self.server(state, "second")["call_count"], 0)
        second = await self.call(gateway, second_alias, {"text": "FROM_SECOND"}, error=False)
        self.assertEqual(second["structuredContent"], {"text": "FROM_SECOND"})
        state = await self.state()
        self.assertEqual(self.server(state, "demo")["call_count"], 1)
        self.assertEqual(self.server(state, "second")["call_count"], 1)

        # Disabling one source never removes or reroutes the other same-named tool.
        await self.enable("mcp:second", "off")
        self.assertEqual(await self.names(gateway), [demo_alias])
        await self.call(gateway, second_alias, {"text": "MUST_NOT_FORWARD"}, error=True)
        again = await self.call(gateway, demo_alias, {"text": "STILL_DEMO"}, error=False)
        self.assertEqual(again["structuredContent"], {"text": "STILL_DEMO"})
        state = await self.state()
        self.assertEqual(self.server(state, "demo")["call_count"], 2)
        self.assertEqual(self.server(state, "second")["call_count"], 1)
        for sid in ("demo", "second"):
            native = self.server(state, sid)
            self.assertEqual(native["allowed"], ["echo"])
            self.assertEqual(native["extensions"], [])
            self.assertEqual({item["name"] for item in native["tools"]}, {"get_courses", "get_todos", "echo"})
        aggregate = self.server(state, gateway)
        self.assertEqual(aggregate["tools"], [])
        self.assertEqual(aggregate["allowed"], [])
        self.assertEqual(aggregate["extensions"], [demo_alias])
        self.assertFalse(set(aggregate["extensions"]).intersection(
            {"read_text", "list_directory", "write_text", "request_shell"}
        ))
        direct = await self.call("second", "echo", {"text": "NATIVE_SECOND"}, error=False)
        self.assertEqual(direct["structuredContent"], {"text": "NATIVE_SECOND"})

        stale = state["library"]["revision"]
        await self.enable("mcp:demo", "off")
        await self.library("set", revision=stale, status=409, key="mcp:demo", mode="on")
        self.assertEqual((await self.state())["library"]["services"], [
            {**item, "enabled": False} for item in state["library"]["services"]
        ])

    async def test_skill_authorization_privacy_reload_and_stale_revision(self):
        gateway = await self.create_gateway()
        imported_revision = (await self.state())["library"]["revision"]
        await self.library("import", text=SKILL_ALPHA)
        await self.library("import", text=SKILL_BETA)
        state = await self.state()
        skills = {item["name"]: item for item in state["library"]["skills"]}
        self.assertEqual(skills, {
            "alpha-skill": {"name": "alpha-skill", "description": "仅公开阿尔法说明", "enabled": False},
            "beta-skill": {"name": "beta-skill", "description": "仅公开贝塔说明", "enabled": False},
        })
        self.assertEqual(await self.names(gateway), [])
        await self.call(gateway, "list_skills", error=True)
        exposed = json.dumps(state, ensure_ascii=False)
        saved = self.store.path.read_text("utf-8")
        for private in ("PRIVATE_ALPHA_SKILL_BODY", "PRIVATE_BETA_SKILL_BODY"):
            self.assertNotIn(private, exposed)
            self.assertNotIn(private, saved)
        self.assertNotIn("sealed", exposed)
        self.assertIn("sealed", saved)

        await self.enable("skill:alpha-skill")
        self.assertEqual(await self.names(gateway), ["list_skills", "read_skill"])
        listed = await self.call(gateway, "list_skills", error=False)
        self.assertEqual(json.loads(listed["content"][0]["text"]), {
            "skills": [{"name": "alpha-skill", "description": "仅公开阿尔法说明"}]
        })
        self.assertNotIn("PRIVATE_", json.dumps(listed, ensure_ascii=False))
        denied = await self.call(gateway, "read_skill", {"name": "beta-skill"}, error=True)
        self.assertNotIn("PRIVATE_BETA_SKILL_BODY", json.dumps(denied, ensure_ascii=False))
        read = await self.call(gateway, "read_skill", {"name": "alpha-skill"}, error=False)
        self.assertEqual(len(read["content"]), 1)
        self.assertEqual(read["content"][0]["text"], SKILL_ALPHA)
        self.assertNotIn("PRIVATE_BETA_SKILL_BODY", read["content"][0]["text"])

        # Reconstruct the store and hub from disk, then exercise the reloaded route itself.
        reloaded_store = Store(self.store.path, self.store.codex)
        self.assertEqual(reloaded_store.settings.library.enabled, ["skill:alpha-skill"])
        self.assertEqual(set(reloaded_store.settings.library.skills), {"alpha-skill", "beta-skill"})
        reloaded = Hub(reloaded_store, BASE)
        self.addAsyncCleanup(reloaded.close)
        backend = reloaded.backends[gateway]
        await backend.start()
        token = caller.set((False, backend.local_token))
        try:
            tools = await backend.list_tools()
            self.assertEqual([tool.name for tool in tools], ["list_skills", "read_skill"])
            result = await backend.call("list_skills", {})
        finally:
            caller.reset(token)
        self.assertFalse(result.isError)
        self.assertEqual(json.loads(result.content[0].text), {
            "skills": [{"name": "alpha-skill", "description": "仅公开阿尔法说明"}]
        })

        await self.library(
            "remove", revision=imported_revision, status=409, key="skill:beta-skill"
        )
        unchanged = await self.state()
        self.assertEqual(
            {item["name"] for item in unchanged["library"]["skills"]},
            {"alpha-skill", "beta-skill"},
        )
        await self.library("remove", key="skill:beta-skill")
        state = await self.state()
        self.assertEqual([item["name"] for item in state["library"]["skills"]], ["alpha-skill"])
        self.assertEqual(await self.names(gateway), ["list_skills", "read_skill"])

    async def test_workspace_inherit_enable_disable_for_mcp_and_skill(self):
        gateway = await self.create_gateway()
        await self.enable("mcp:demo")
        state = await self.state()
        demo_alias = self.extension(state, self.workspace, "mcp_demo__")
        self.assertEqual(self.server(state, gateway)["extensions"], [demo_alias])
        self.assertEqual(self.server(state, self.workspace)["extensions"], [demo_alias])

        await self.enable("mcp:demo", "off", self.workspace)
        state = await self.state()
        self.assertEqual(self.server(state, self.workspace)["extensions"], [])
        self.assertEqual(self.server(state, gateway)["extensions"], [demo_alias])
        await self.call(self.workspace, demo_alias, {"text": "WORKSPACE_OFF"}, error=True)
        native = await self.call(self.workspace, "read_text", {"path": "hello.txt"}, error=False)
        self.assertIn("hello from isolated workspace", native["content"][0]["text"])
        self.assertNotIn(str(self.workspace_root), native["content"][0]["text"])

        await self.enable("mcp:demo", "on", self.workspace)
        self.assertEqual(self.server(await self.state(), self.workspace)["extensions"], [demo_alias])
        await self.enable("mcp:demo", "inherit", self.workspace)
        self.assertEqual(self.server(await self.state(), self.workspace)["extensions"], [demo_alias])
        await self.enable("mcp:demo", "off")
        self.assertEqual(self.server(await self.state(), self.workspace)["extensions"], [])
        self.assertEqual(self.server(await self.state(), gateway)["extensions"], [])
        await self.enable("mcp:demo", "on", self.workspace)
        state = await self.state()
        self.assertEqual(self.server(state, self.workspace)["extensions"], [demo_alias])
        self.assertEqual(self.server(state, gateway)["extensions"], [])
        await self.enable("mcp:demo", "inherit", self.workspace)
        self.assertEqual(self.server(await self.state(), self.workspace)["extensions"], [])

        await self.library("import", text=SKILL_ALPHA)
        self.assertEqual(self.server(await self.state(), self.workspace)["extensions"], [])
        await self.enable("skill:alpha-skill", "on", self.workspace)
        state = await self.state()
        self.assertEqual(self.server(state, self.workspace)["extensions"], ["list_skills", "read_skill"])
        self.assertEqual(self.server(state, gateway)["extensions"], [])
        listed = await self.call(self.workspace, "list_skills", error=False)
        self.assertEqual(json.loads(listed["content"][0]["text"])["skills"], [
            {"name": "alpha-skill", "description": "仅公开阿尔法说明"}
        ])
        await self.enable("skill:alpha-skill")
        await self.enable("skill:alpha-skill", "inherit", self.workspace)
        self.assertEqual(self.server(await self.state(), self.workspace)["extensions"], ["list_skills", "read_skill"])
        await self.enable("skill:alpha-skill", "off", self.workspace)
        state = await self.state()
        self.assertEqual(self.server(state, self.workspace)["extensions"], [])
        self.assertEqual(self.server(state, gateway)["extensions"], ["list_skills", "read_skill"])
        await self.call(self.workspace, "read_skill", {"name": "alpha-skill"}, error=True)
        self.assertEqual(state["library"]["overrides"], {
            self.workspace: {"skill:alpha-skill": "off"}
        })
        native = self.server(state, self.workspace)
        self.assertNotIn("list_skills", native["allowed"])
        self.assertTrue({"read_text", "write_text", "edit_text"} <= set(native["allowed"]))

    async def test_standard_hybrid_include_extensions_but_draft_does_not(self):
        await self.enable("mcp:demo")
        await self.library("import", text=SKILL_ALPHA)
        await self.enable("skill:alpha-skill")
        state = await self.state()
        demo_alias = self.extension(state, self.workspace, "mcp_demo__")
        self.assertEqual(
            self.server(state, self.workspace)["extensions"],
            [demo_alias, "list_skills", "read_skill"],
        )

        issued, url, confirmed = await self.issue_link(self.workspace)
        state = await self.state()
        self.assertEqual(confirmed, self.server(state, self.workspace)["workspace_link_tools"])
        self.assertTrue({demo_alias, "list_skills", "read_skill"} <= set(confirmed))
        forwarded = await self.call(
            self.workspace, demo_alias, {"text": "STANDARD_LINK"}, url=url, error=False
        )
        self.assertEqual(forwarded["structuredContent"], {"text": "STANDARD_LINK"})
        native = await self.call(
            self.workspace, "read_text", {"path": "hello.txt"}, url=url, error=False
        )
        self.assertIn("hello from isolated workspace", native["content"][0]["text"])
        listed = await self.call(self.workspace, "list_skills", url=url, error=False)
        self.assertEqual(json.loads(listed["content"][0]["text"])["skills"][0]["name"], "alpha-skill")
        await self.api("workspace-revoke", sid=self.workspace, nonce=issued["nonce"])
        await self.rpc(self.workspace, url=url, status=404)

        issued, url, confirmed = await self.issue_link(self.workspace, mode="hybrid")
        state = await self.state()
        self.assertEqual(confirmed, self.server(state, self.workspace)["workspace_hybrid_link_tools"])
        self.assertTrue({demo_alias, "list_skills", "read_skill", "draft_batch"} <= set(confirmed))
        forwarded = await self.call(
            self.workspace, demo_alias, {"text": "HYBRID_LINK"}, url=url, error=False
        )
        self.assertEqual(forwarded["structuredContent"], {"text": "HYBRID_LINK"})
        await self.api("workspace-revoke", sid=self.workspace, nonce=issued["nonce"])

        issued, url, confirmed = await self.issue_link(self.workspace, mode="draft")
        self.assertEqual(confirmed, ["read_text", "write_text", "edit_text"])
        self.assertFalse({demo_alias, "list_skills", "read_skill"}.intersection(confirmed))
        for name, arguments in (
            (demo_alias, {"text": "DRAFT_MUST_NOT_FORWARD"}),
            ("list_skills", {}),
            ("read_skill", {"name": "alpha-skill"}),
        ):
            await self.call(self.workspace, name, arguments, url=url, error=True)
        native = await self.call(
            self.workspace, "read_text", {"path": "hello.txt"}, url=url, error=False
        )
        self.assertIn("hello from isolated workspace", native["content"][0]["text"])
        await self.api("workspace-revoke", sid=self.workspace, nonce=issued["nonce"])

    async def test_public_confirmation_and_library_change_revoke_old_link(self):
        gateway = await self.create_gateway()
        await self.enable("mcp:demo")
        await self.library("import", text=SKILL_ALPHA)
        await self.enable("skill:alpha-skill")
        backend = self.hub.backends[gateway]
        allowed = backend.allowed()
        self.assertEqual(len(allowed), 3)
        self.assertTrue(allowed[0].startswith("mcp_demo__"))
        self.assertEqual(allowed[1:], ["list_skills", "read_skill"])
        await self.api("public", sid=gateway, confirm=allowed[:-1], status=409)
        self.assertIsNone(backend.grant)
        await self.api("public", sid=gateway, confirm=allowed)

        issued, old_url, confirmed = await self.issue_link(gateway)
        self.assertEqual(confirmed, allowed)
        alias = allowed[0]
        result = await self.call(gateway, alias, {"text": "PUBLIC_BEFORE"}, url=old_url, error=False)
        self.assertEqual(result["structuredContent"], {"text": "PUBLIC_BEFORE"})

        old_revision = (await self.state())["library"]["revision"]
        await self.enable("mcp:demo", "off")
        self.assertIsNone(backend.grant)
        await self.rpc(gateway, url=old_url, status=404)
        await self.library(
            "set", revision=old_revision, status=409, key="mcp:demo", mode="on"
        )
        self.assertEqual(backend.allowed(), ["list_skills", "read_skill"])
        await self.api("public", sid=gateway, confirm=allowed, status=409)
        await self.api("public", sid=gateway, confirm=backend.allowed())
        await self.rpc(gateway, url=old_url, status=404)

        issued, new_url, confirmed = await self.issue_link(gateway)
        self.assertEqual(confirmed, ["list_skills", "read_skill"])
        await self.call(gateway, alias, {"text": "PUBLIC_AFTER_REVOKED"}, url=new_url, error=True)
        listed = await self.call(gateway, "list_skills", url=new_url, error=False)
        self.assertEqual(json.loads(listed["content"][0]["text"])["skills"][0]["name"], "alpha-skill")
        await self.api("workspace-revoke", sid=gateway, nonce=issued["nonce"])
        await self.rpc(gateway, url=new_url, status=404)


if __name__ == "__main__":
    unittest.main()
