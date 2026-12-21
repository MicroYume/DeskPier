"""Management-only whole-draft preview, using real loopback MCP and temporary files."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from gateway.config import ROOT, Store
from gateway.runtime import Hub
from gateway.server import bind, serve
from gateway.workspace.storage import handle


def temporary(case):
    folder = tempfile.TemporaryDirectory(prefix="gateway-draft-panel-")
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


class SimulatedCrash(BaseException):
    pass


@unittest.skipUnless(sys.platform == "win32", "Windows workspace")
class DraftPanelTests(unittest.IsolatedAsyncioTestCase):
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

    async def recreate_hub(self):
        await self.client.aclose()
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 20)
        self.hub = Hub(self.store, "https://gateway.example.ts.net:8443")
        socks = [bind(0) for _ in range(3)]
        self.local = f"http://127.0.0.1:{socks[0].getsockname()[1]}"
        self.panel = f"http://127.0.0.1:{socks[1].getsockname()[1]}"
        self.edge = f"http://127.0.0.1:{socks[2].getsockname()[1]}"
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, socks, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)

    async def api(self, operation, *, status=200, **params):
        response = await self.client.post(
            self.panel + "/api/" + operation,
            json={"id": getattr(self, "sid", ""), **params},
            headers={"Authorization": "Bearer " + self.hub.admin_token},
        )
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def rpc(self, method, params=None, *, url=None, status=200):
        response = await self.client.post(
            url,
            headers={"Accept": "application/json, text/event-stream", "Host": "gateway.example.ts.net:8443"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )
        self.assertEqual(response.status_code, status, response.text[:300])
        if status == 200:
            return response.json()["result"]

    async def list_at(self, url):
        return (await self.rpc("tools/list", url=url))["tools"]

    async def call_at(self, url, name, **arguments):
        result = await self.rpc("tools/call", {"name": name, "arguments": arguments}, url=url)
        text = result["content"][0]["text"]
        if result.get("isError"):
            return {"error": text}
        return json.loads(text)

    async def issue(self, *, mode="draft", duration=15, advanced=False):
        await self.api("tools", allowed=["read_text", "write_text", "edit_text"])
        await self.api("public", confirm=self.backend.allowed())
        actual = self.backend.workspace_link_tools()
        confirmed = (
            self.backend.workspace_link_tools(draft=True, advanced=advanced)
            if mode == "draft"
            else actual
        )
        extra = {"advanced": True} if advanced else {}
        issued = await self.api(
            "workspace-link",
            confirm=confirmed,
            **({} if mode is None else {"mode": mode}),
            **extra,
        )
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        await self.list_at(url)
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=confirmed,
            duration=duration,
            **({} if mode is None else {"mode": mode}),
            **extra,
        )
        return issued, url

    async def local_call(self, name, **arguments):
        response = await self.client.post(
            self.local + "/mcp/" + self.sid,
            headers={
                "Authorization": "Bearer " + self.backend.local_token,
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                  "params": {"name": name, "arguments": arguments}},
        )
        self.assertEqual(response.status_code, 200, response.text[:300])
        data = response.json()["result"]
        text = data["content"][0]["text"]
        return {"error": text} if data.get("isError") else json.loads(text)

    def interrupt_group(self, changes):
        journal = self.backend.workspace.journal
        original_save = journal.save

        def crash_after_all_applied(entries):
            result = original_save(entries)
            progress = entries[0].get("progress", {}) if entries and entries[0].get("pending") else {}
            if len(progress) == len(changes) and all(
                item["state"] == "applied" for item in progress.values()
            ):
                raise SimulatedCrash()
            return result

        with patch.object(journal, "save", side_effect=crash_after_all_applied):
            with self.assertRaises(SimulatedCrash):
                journal.commit_draft(changes)

    async def cold_start_progress(self, target):
        (self.root / "one.txt").write_bytes(b"OLD")
        self.backend.workspace.journal.commit_draft({"seed.txt": {"before": None, "after": "seed"}})
        self.backend.spec.enabled = False
        self.store.save()
        script = r'''
import os, sys
from pathlib import Path
from gateway.config import Store
from gateway.workspace.history import Journal
store = Store(Path(sys.argv[1]))
sid, target = sys.argv[2], sys.argv[3]
code = int(sys.argv[4])
journal = Journal(store.path, sid, store.settings.servers[sid].workspace)
journal.load()
original_save = journal.save
def crashing_save(entries):
    original_save(entries)
    progress = entries[0].get("progress", {}) if entries and entries[0].get("pending") else {}
    states = [item["state"] for item in progress.values()]
    if len(progress) == 2 and states == [target, "planned"]:
        os._exit(code)
journal.save = crashing_save
journal.commit_draft({
    "one.txt": {"before": "OLD", "after": "NEW"},
    "empty.txt": {"before": None, "after": ""},
})
'''
        code = 24 if target == "planned" else 25
        completed = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", script, str(self.store.path), self.sid, target, str(code)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(completed.returncode, code, completed.stderr)
        await self.recreate_hub()
        self.assertEqual(self.backend.state, "stopped")
        self.assertFalse(self.backend.workspace.journal.loaded)
        with patch.object(
            self.backend.workspace.journal, "recovery_preview",
            side_effect=AssertionError("状态轮询不得扫描文件正文"),
        ):
            state = await self.api("state")
        return next(item for item in state["servers"] if item["id"] == self.sid)["workspace"]

    async def test_cold_start_planned_progress_first_state(self):
        workspace = await self.cold_start_progress("planned")
        self.assertEqual(workspace["recovery"], {"active": True, "count": 0, "unreadable": False})
        self.assertEqual([item["op"] for item in workspace["history"]], ["draft"])
        preview = await self.api("recovery-preview")
        self.assertEqual(preview["files"], [])
        result = await self.api("recovery-apply", confirm=preview["confirm"])
        self.assertEqual(result["count"], 0)
        self.assertEqual((self.root / "one.txt").read_bytes(), b"OLD")
        self.assertFalse((self.root / "empty.txt").exists())
        self.assertIsNone(self.backend.workspace.journal.recovery)

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_cold_start_applied_progress_first_state(self):
        from playwright.async_api import async_playwright, expect

        workspace = await self.cold_start_progress("applied")
        self.assertEqual(workspace["recovery"], {"active": True, "count": 1, "unreadable": False})
        self.assertEqual([item["op"] for item in workspace["history"]], ["draft"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await expect(page.locator("#overview-pane h1")).to_be_visible()
            await expect(page.locator("#recovery-panel")).to_contain_text("1 项待处理")
            await expect(page.locator(f'article[data-sid="{self.sid}"] button.row')).to_have_attribute('aria-expanded', 'true')
            await expect(page.locator('.workspace-summary')).to_contain_text('1 项待恢复')
            await page.locator("[data-op=recovery-preview]").click()
            await expect(page.locator("#recovery-files")).to_contain_text("one.txt")
            await expect(page.locator("#recovery-files")).not_to_contain_text("empty.txt")
            await page.locator("#recovery-confirm").click()
            await expect(page.locator("#recovery-panel")).to_have_count(0)
            self.assertEqual((self.root / "one.txt").read_bytes(), b"OLD")
            self.assertFalse((self.root / "empty.txt").exists())
            self.assertFalse(errors, errors)
            self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), 360)
            await browser.close()

    async def test_preview_two_files_merge_revert_empty_and_regular_link(self):
        issued, url = await self.issue()
        empty = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(empty, {"nonce": issued["nonce"], "count": 0, "files": []})
        await self.call_at(url, "edit_text", path="hello.txt", find="hello", replacement="phase1")
        await self.call_at(url, "edit_text", path="hello.txt", find="phase1", replacement="最终")
        await self.call_at(url, "write_text", path="new.txt", text="第一行\r\n第二行")
        before = await self.api("state")
        self.assertNotIn("最终", str(before))
        self.assertNotIn("第一行", str(before))
        link = next(b for b in before["servers"] if b["id"] == self.sid)["workspace_link"]
        self.assertEqual(link["mode"], "draft")
        self.assertEqual(link["changed_files"], 2)

        preview = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(preview["nonce"], issued["nonce"])
        self.assertEqual(preview["count"], 2)
        self.assertEqual(len(preview["files"]), 2)
        first = next(item for item in preview["files"] if item["path"] == "hello.txt")
        second = next(item for item in preview["files"] if item["path"] == "new.txt")
        self.assertEqual(first["kind"], "modified")
        self.assertEqual(first["before"], "hello\r\n")
        self.assertEqual(first["after"], "最终\r\n")
        self.assertEqual(first["diff"], "@@ hello.txt · 第 1 行 @@\n- hello␍\n+ 最终␍")
        self.assertEqual(second["kind"], "created")
        self.assertIsNone(second["before"])
        self.assertEqual(second["after"], "第一行\r\n第二行")
        self.assertIn("第一行␍", second["diff"])
        self.assertIn("第二行", second["diff"])
        self.assertNotIn("phase1", first["diff"])
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual(self.backend.workspace.pending, {})
        self.assertEqual(self.backend.workspace.journal.entries, [])
        self.assertEqual([tool["name"] for tool in await self.list_at(url)], ["read_text", "write_text", "edit_text"])

        await self.call_at(url, "edit_text", path="hello.txt", find="最终", replacement="hello")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(preview["count"], 1)
        self.assertEqual([item["path"] for item in preview["files"]], ["new.txt"])
        await self.call_at(url, "write_text", path="new.txt", text="")
        empty_file = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(empty_file["files"][0]["after"], "")
        self.assertIn("[空文件]", empty_file["files"][0]["diff"])
        await self.call_at(url, "write_text", path="new.txt", text="临时")
        await self.call_at(url, "write_text", path="hello.txt", text="hello\r\n")
        empty = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(empty["count"], 1)
        self.assertEqual([item["path"] for item in empty["files"]], ["new.txt"])
        self.assertEqual(self.backend.grant.workspace_link.info()["changed_files"], 1)
        reverted = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(reverted["files"][0]["kind"], "created")
        (self.root / "baseline.txt").write_text("original", "utf-8")
        await self.api("workspace-revoke", nonce=issued["nonce"])
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="baseline.txt", text="changed")
        await self.call_at(url, "write_text", path="baseline.txt", text="original")
        empty = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["files"], [])
        self.assertNotIn("第一行", str(empty))
        self.assertEqual(self.backend.grant.workspace_link.info()["changed_files"], 0)

        await self.api("workspace-revoke", nonce=issued["nonce"])
        await self.api("draft-preview", nonce=issued["nonce"], status=409)
        ordinary_issued, ordinary = await self.issue(mode=None)
        await self.api("draft-preview", nonce=ordinary_issued["nonce"], status=409)
        pending = await self.call_at(ordinary, "edit_text", path="hello.txt", find="hello", replacement="普通")
        self.assertEqual(pending["status"], "pending")

    async def test_preview_disconnect_while_queued_or_generated_is_conflict(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="排队时的草稿")
        queued = asyncio.Event()
        original_backend_preview = self.backend.draft_preview

        async def marked_preview(nonce):
            queued.set()
            return await original_backend_preview(nonce)

        with patch.object(self.backend, "draft_preview", side_effect=marked_preview):
            async with self.backend.serial:
                task = asyncio.create_task(self.api("draft-preview", nonce=issued["nonce"], status=409))
                await asyncio.wait_for(queued.wait(), 2)
                self.hub.disconnect_all()
            queued_response = await task
        self.assertNotIn("files", queued_response)
        self.assertNotIn("排队时的草稿", str(queued_response))
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="生成后的草稿")
        original_preview = self.backend.workspace.draft_preview

        async def disconnect_generated(link):
            result = await original_preview(link)
            self.hub.disconnect_all()
            return result

        with patch.object(self.backend.workspace, "draft_preview", side_effect=disconnect_generated):
            generated = await self.api("draft-preview", nonce=issued["nonce"], status=409)
        self.assertNotIn("files", generated)
        self.assertNotIn("生成后的草稿", str(generated))
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

    async def test_preview_conflict_is_all_or_nothing_and_late_preview_is_rejected(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="草稿")
        await self.call_at(url, "write_text", path="new.txt", text="新文件")
        (self.root / "hello.txt").write_text("外部修改", "utf-8")
        await self.api("draft-preview", nonce=issued["nonce"], status=409)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "外部修改")
        self.assertFalse((self.root / "new.txt").exists())
        (self.root / "hello.txt").write_bytes(self.original)

        original_changes = self.backend.grant.workspace_link.draft.changes
        def revoke_changes():
            link = self.backend.grant.workspace_link
            self.backend.grant.workspace_link = None
            link.discard_draft()
            return original_changes()
        with patch.object(self.backend.grant.workspace_link.draft, "changes", side_effect=revoke_changes):
            await self.api("draft-preview", nonce=issued["nonce"], status=409)
        _, fresh = await self.issue()
        self.assertEqual((await self.call_at(fresh, "read_text", path="hello.txt"))["text"], "hello\r\n")

    async def test_preview_expiry_nonce_and_unselected_mode_are_rejected(self):
        issued, url = await self.issue(duration=1)
        await self.call_at(url, "write_text", path="hello.txt", text="草稿")
        await self.api("draft-preview", nonce="wrong", status=409)
        end = self.backend.info()["workspace_link"]["expires"]
        with patch("gateway.course_link.time", return_value=end):
            await self.api("draft-preview", nonce=issued["nonce"], status=409)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

    async def test_preview_generated_then_link_replaced_cannot_return_old_content(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="secret-draft")
        original_preview = self.backend.workspace.draft_preview
        async def replaced_preview(link):
            result = await original_preview(link)
            self.backend.grant.workspace_link = None
            return result
        with patch.object(self.backend.workspace, "draft_preview", side_effect=replaced_preview):
            await self.api("draft-preview", nonce=issued["nonce"], status=409)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

    async def test_preview_serializes_with_editing_and_rechecks_before_response(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="初稿")
        seen = []
        from gateway.runtime import caller

        async def concurrent_edit():
            guard = caller.set((True, self.backend.grant.workspace_link))
            try:
                await self.backend.call("write_text", {"path": "hello.txt", "text": "更新"})
            finally:
                caller.reset(guard)
        original_preview = self.backend.workspace.draft_preview
        async def delayed_preview(link):
            seen.append("preview-start")
            result = await original_preview(link)
            seen.append("preview-end")
            return result
        with patch.object(self.backend.workspace, "draft_preview", side_effect=delayed_preview):
            task = asyncio.create_task(self.api("draft-preview", nonce=issued["nonce"]))
            await asyncio.sleep(0)
            edit = asyncio.create_task(concurrent_edit())
            result, _ = await asyncio.gather(task, edit)
        self.assertEqual(seen, ["preview-start", "preview-end"])
        self.assertEqual(result["files"][0]["after"], "更新")
        self.assertEqual(result["count"], 1)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

    async def test_advanced_panel_state_preview_apply_and_revision(self):
        issued, url = await self.issue(advanced=True)
        state = await self.api("state")
        link = next(item for item in state["servers"] if item["id"] == self.sid)["workspace_link"]
        self.assertTrue(link["advanced"])
        self.assertEqual(link["revision"], 0)
        self.assertEqual(
            link["tools"],
            ["read_text", "write_text", "edit_text", "draft_status", "draft_batch"],
        )
        batch = {
            "expected_revision": 0,
            "operations": [
                {"op": "write_text", "path": "hello.txt", "text": "advanced panel"},
                {"op": "write_text", "path": "new.txt", "text": "second"},
            ],
        }
        result = await self.call_at(url, "draft_batch", **batch)
        self.assertEqual(result["revision"], 1)
        state = await self.api("state")
        link = next(item for item in state["servers"] if item["id"] == self.sid)["workspace_link"]
        self.assertEqual(link["revision"], 1)
        self.assertEqual(link["changed_files"], 2)
        self.assertNotIn("advanced panel", str(state))
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(preview["count"], 2)
        await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"])
        link = self.backend.grant.workspace_link
        self.assertEqual(link.revision, 2)
        self.assertEqual(link.info()["changed_files"], 0)
        self.assertIn("draft_status", (await self.call_at(url, "draft_batch", **batch))["error"])
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

    async def test_advanced_batch_respects_pending_recovery_after_restart(self):
        self.interrupt_group({"hello.txt": {"before": "hello\r\n", "after": "interrupted"}})
        await self.api("restart")
        journal = self.backend.workspace.journal
        self.assertIsNotNone(journal.recovery)
        _, url = await self.issue(advanced=True)
        link = self.backend.grant.workspace_link
        arguments = {"path": "hello.txt", "text": "must stay blocked"}
        single = await self.call_at(url, "write_text", **arguments, expected_revision=0)
        batch = await self.call_at(
            url,
            "draft_batch",
            expected_revision=0,
            operations=[{"op": "write_text", **arguments}],
        )
        self.assertIn("恢复", single.get("error", ""), single)
        self.assertIn("恢复", batch.get("error", ""), batch)
        self.assertEqual(link.revision, 0)
        self.assertIsNone(link.draft)
        self.assertEqual(
            await self.call_at(url, "draft_status"),
            {"revision": 0, "changed_files": 0, "files": []},
        )
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "interrupted")
        self.assertIsNotNone(journal.recovery)

    async def test_draft_apply_round_trip_and_next_batch(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="第一版\r\n第二行")
        await self.call_at(url, "write_text", path="empty.txt", text="")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertEqual(preview["count"], 2)
        self.assertIsInstance(preview.get("confirm"), str)
        self.assertTrue(preview["confirm"])
        self.assertNotIn(preview["confirm"], str(await self.api("state")))
        deadline = self.backend.grant.workspace_link.expires

        applied = await self.api(
            "draft-apply", nonce=issued["nonce"], confirm=preview["confirm"]
        )
        self.assertEqual(applied["count"], 2)
        self.assertEqual((self.root / "hello.txt").read_bytes(), "第一版\r\n第二行".encode())
        self.assertEqual((self.root / "empty.txt").read_bytes(), b"")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)
        self.assertEqual(self.backend.workspace.journal.entries[0]["op"], "draft")
        link = self.backend.grant.workspace_link
        self.assertIs(link.draft, None)
        self.assertEqual(link.expires, deadline)
        self.assertEqual(link.info()["changed_files"], 0)
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "第一版\r\n第二行")

        await self.call_at(url, "edit_text", path="hello.txt", find="第一版", replacement="第二批")
        await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"], status=409)
        self.assertEqual((self.root / "hello.txt").read_bytes(), "第一版\r\n第二行".encode())
        second = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertNotEqual(second["confirm"], preview["confirm"])
        await self.api("draft-apply", nonce=issued["nonce"], confirm=second["confirm"])
        self.assertEqual((self.root / "hello.txt").read_bytes(), "第二批\r\n第二行".encode())
        self.assertEqual([item["op"] for item in self.backend.workspace.journal.entries], ["draft", "draft"])
        empty = await self.api("draft-preview", nonce=issued["nonce"])
        self.assertNotIn("confirm", empty)
        await self.api("draft-apply", nonce=issued["nonce"], confirm="", status=409)

    async def test_draft_apply_binds_snapshot_link_workspace_and_exact_request(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="first")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        await self.call_at(url, "write_text", path="hello.txt", text="second")
        await self.call_at(url, "write_text", path="hello.txt", text="hello\r\n")
        await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"], status=409)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertEqual(self.backend.workspace.journal.entries, [])
        self.assertEqual((await self.api("draft-preview", nonce=issued["nonce"]))["count"], 0)

        await self.call_at(url, "write_text", path="hello.txt", text="server snapshot")
        current = await self.api("draft-preview", nonce=issued["nonce"])
        await self.api("draft-apply", nonce="wrong", confirm=current["confirm"], status=409)
        await self.api(
            "draft-apply", nonce=issued["nonce"], confirm=current["confirm"],
            path="hello.txt", after="attacker", status=409,
        )
        other_root = temporary(self)
        (other_root / "hello.txt").write_text("other", "utf-8")
        other = await self.api("add-folder", id="", path=str(other_root))
        await self.api(
            "draft-apply", id=other["id"], nonce=issued["nonce"],
            confirm=current["confirm"], status=409,
        )
        self.assertEqual((other_root / "hello.txt").read_text("utf-8"), "other")
        await self.api("draft-apply", nonce=issued["nonce"], confirm=current["confirm"])
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "server snapshot")

    async def test_draft_apply_concurrent_retry_and_queued_revoke(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="once")
        first = await self.api("draft-preview", nonce=issued["nonce"])
        second = await self.api("draft-preview", nonce=issued["nonce"])

        def apply_request(ticket):
            return self.client.post(
                self.panel + "/api/draft-apply",
                json={"id": self.sid, "nonce": issued["nonce"], "confirm": ticket},
                headers={"Authorization": "Bearer " + self.hub.admin_token},
            )

        responses = await asyncio.gather(
            apply_request(first["confirm"]), apply_request(first["confirm"]), apply_request(second["confirm"])
        )
        self.assertEqual(sorted(response.status_code for response in responses), [200, 409, 409])
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "once")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)
        await self.api("draft-apply", nonce=issued["nonce"], confirm=first["confirm"], status=409)
        await self.api("draft-apply", nonce=issued["nonce"], confirm=second["confirm"], status=409)
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

        await self.call_at(url, "write_text", path="hello.txt", text="must not apply")
        queued_preview = await self.api("draft-preview", nonce=issued["nonce"])
        entered = asyncio.Event()
        original_apply = self.backend.draft_apply

        async def marked_apply(data):
            entered.set()
            return await original_apply(data)

        with patch.object(self.backend, "draft_apply", side_effect=marked_apply):
            async with self.backend.serial:
                task = asyncio.create_task(apply_request(queued_preview["confirm"]))
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.wait_for(self.api("workspace-revoke", nonce=issued["nonce"]), 2)
            response = await asyncio.wait_for(task, 5)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "once")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

    async def test_draft_apply_queue_permission_expiry_and_disconnect_after_start(self):
        for scenario in ("permission", "expiry"):
            issued, url = await self.issue()
            await self.call_at(url, "write_text", path="hello.txt", text=scenario)
            preview = await self.api("draft-preview", nonce=issued["nonce"])
            entered = asyncio.Event()
            original_apply = self.backend.draft_apply

            async def marked_apply(data):
                entered.set()
                return await original_apply(data)

            with patch.object(self.backend, "draft_apply", side_effect=marked_apply):
                async with self.backend.serial:
                    task = asyncio.create_task(self.client.post(
                        self.panel + "/api/draft-apply",
                        json={"id": self.sid, "nonce": issued["nonce"], "confirm": preview["confirm"]},
                        headers={"Authorization": "Bearer " + self.hub.admin_token},
                    ))
                    await asyncio.wait_for(entered.wait(), 2)
                    if scenario == "permission":
                        await asyncio.wait_for(self.api(
                            "tools", allowed=["read_text"]  # Actually revoke both writes while queued.
                        ), 2)
                    else:
                        self.backend.grant.workspace_link.expires = 0
                response = await asyncio.wait_for(task, 5)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
            self.assertEqual(self.backend.workspace.journal.entries, [])

        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="committed before disconnect")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        original_commit = self.backend.workspace.journal.commit_draft

        def commit_and_disconnect(changes):
            result = original_commit(changes)
            self.hub.disconnect_all()
            return result

        with patch.object(self.backend.workspace.journal, "commit_draft", side_effect=commit_and_disconnect):
            result = await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"])
        self.assertEqual(result["count"], 1)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "committed before disconnect")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)
        self.assertIsNone(self.backend.grant)

    async def test_draft_apply_cancellation_settles_worker_and_cleans_draft(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="cancel response")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        started = threading.Event()
        release = threading.Event()
        original = self.backend.workspace.journal.commit_draft

        def blocked_commit(changes):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test worker was not released")
            return original(changes)

        with patch.object(self.backend.workspace.journal, "commit_draft", side_effect=blocked_commit):
            task = asyncio.create_task(self.backend.action("draft-apply", {
                "id": self.sid, "nonce": issued["nonce"], "confirm": preview["confirm"],
            }))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            locks_held = self.backend.serial.locked() and self.backend.change.locked()
            release.set()
            outcome = await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(locks_held, "cancellation released the write locks before the worker settled")
        self.assertIsInstance(outcome[0], asyncio.CancelledError)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "cancel response")
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)
        self.assertIsNone(self.backend.grant.workspace_link.draft)
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "cancel response")

    async def test_recovery_cancellation_settles_worker(self):
        self.interrupt_group({"hello.txt": {"before": "hello\r\n", "after": "recover me"}})
        await self.api("restart")
        preview = await self.api("recovery-preview")
        started = threading.Event()
        release = threading.Event()
        original = self.backend.workspace.journal.recover

        def blocked_recover(approved=None):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test worker was not released")
            return original(approved)

        with patch.object(self.backend.workspace.journal, "recover", side_effect=blocked_recover):
            task = asyncio.create_task(self.backend.action(
                "recovery-apply", {"id": self.sid, "confirm": preview["confirm"]}
            ))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            locks_held = self.backend.serial.locked() and self.backend.change.locked()
            release.set()
            outcome = await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(locks_held, "cancellation released recovery locks before the worker settled")
        self.assertIsInstance(outcome[0], asyncio.CancelledError)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertIsNone(self.backend.workspace.journal.recovery)

    async def test_undo_cancellation_settles_worker(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="undo target")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        applied = await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"])
        history = await self.api("history-preview", request_id=applied["request_id"])
        started = threading.Event()
        release = threading.Event()
        original = self.backend.workspace.journal.commit

        def blocked_commit(change):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test worker was not released")
            return original(change)

        with patch.object(self.backend.workspace.journal, "commit", side_effect=blocked_commit):
            task = asyncio.create_task(self.backend.action("undo", {
                "id": self.sid, "request_id": applied["request_id"], "confirm": history["confirm"],
            }))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            lock_held = self.backend.change.locked()
            release.set()
            outcome = await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(lock_held, "cancellation released undo lock before the worker settled")
        self.assertIsInstance(outcome[0], asyncio.CancelledError)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertEqual([item["op"] for item in self.backend.workspace.journal.entries], ["undo_draft", "draft"])

    async def test_group_history_preview_conflict_and_undo(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="组内修改\r\n")
        await self.call_at(url, "write_text", path="empty.txt", text="")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        applied = await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"])
        key = applied["request_id"]
        (self.root / "hello.txt").write_text("外部修改", "utf-8")

        history = await self.api("history-preview", request_id=key)
        self.assertEqual(history["op"], "undo_draft")
        self.assertEqual(len(history["files"]), 2)
        modified = next(item for item in history["files"] if item["path"] == "hello.txt")
        removed = next(item for item in history["files"] if item["path"] == "empty.txt")
        self.assertEqual(modified["kind"], "modified")
        self.assertIn("- 组内修改", modified["diff"])
        self.assertIn("+ hello", modified["diff"])
        self.assertEqual(removed["kind"], "deleted")
        self.assertIsNone(removed["after"])
        self.assertIn("- [空文件]", removed["diff"])
        await self.api("undo", request_id=key, confirm=history["confirm"], status=409)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "外部修改")
        self.assertTrue((self.root / "empty.txt").exists())
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)

        (self.root / "hello.txt").write_bytes("组内修改\r\n".encode())
        history = await self.api("history-preview", request_id=key)
        await self.api("undo", request_id=key, confirm=history["confirm"])
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "empty.txt").exists())
        self.assertEqual([item["op"] for item in self.backend.workspace.journal.entries], ["undo_draft", "draft"])

    async def test_recovery_preview_restart_guards_and_apply(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="history base")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        applied = await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"])
        self.interrupt_group({
            "hello.txt": {"before": "history base", "after": "interrupted secret"},
            "new.txt": {"before": None, "after": "new secret"},
        })
        await self.api("restart")
        self.assertIsNone(self.backend.grant)
        state = await self.api("state")
        workspace = next(item for item in state["servers"] if item["id"] == self.sid)["workspace"]
        self.assertEqual(workspace["recovery"], {"active": True, "count": 2, "unreadable": False})
        self.assertEqual(workspace["pending"], [])
        self.assertNotIn("interrupted secret", str(state))
        self.assertNotIn("new secret", str(state))

        history = await self.api("history-preview", request_id=applied["request_id"])
        await self.api("undo", request_id=applied["request_id"], confirm=history["confirm"], status=409)
        blocked = await self.local_call("write_text", path="blocked.txt", text="must not write")
        self.assertIn("未完成", blocked["error"])
        self.assertFalse((self.root / "blocked.txt").exists())
        tools = await self.local_call("read_text", path="hello.txt")
        self.assertEqual(tools["text"], "interrupted secret")

        recovery = await self.api("recovery-preview")
        self.assertEqual(recovery["count"], 2)
        self.assertEqual(
            {item["path"]: item["action"] for item in recovery["files"]},
            {"hello.txt": "restore", "new.txt": "remove"},
        )
        self.assertNotIn("interrupted secret", str(recovery))
        self.assertNotIn("new secret", str(recovery))
        self.assertNotIn(recovery["confirm"], str(await self.api("state")))
        await self.api("recovery-apply", confirm=history["confirm"], status=409)
        result = await self.api("recovery-apply", confirm=recovery["confirm"])
        self.assertEqual(result["count"], 2)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "history base")
        self.assertFalse((self.root / "new.txt").exists())
        self.assertIsNone(self.backend.workspace.journal.recovery)
        self.assertEqual(len(self.backend.workspace.journal.entries), 1)
        await self.api("recovery-apply", confirm=recovery["confirm"], status=409)
        self.assertEqual(await self.api("recovery-preview"), {"count": 0, "files": []})

    async def test_recovery_partial_retry_represents_progress(self):
        second = self.root / "second.txt"
        second.write_bytes(b"second old")
        self.interrupt_group({
            "hello.txt": {"before": "hello\r\n", "after": "first new"},
            "second.txt": {"before": "second old", "after": "second new"},
        })
        await self.api("restart")
        first = await self.api("recovery-preview")
        with handle(second, read=True):
            await self.api("recovery-apply", confirm=first["confirm"], status=409)
            self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
            self.assertEqual(second.read_text("utf-8"), "second new")
            workspace = next(
                item for item in (await self.api("state"))["servers"] if item["id"] == self.sid
            )["workspace"]
            self.assertEqual(workspace["recovery"], {"active": True, "count": 1, "unreadable": False})
            progress = self.backend.workspace.journal.recovery["progress"]
            self.assertEqual(progress["hello.txt"]["state"], "restored")
            self.assertEqual(progress["second.txt"]["state"], "applied")
            await self.api("recovery-apply", confirm=first["confirm"], status=409)
            retry = await self.api("recovery-preview")
            self.assertEqual(retry["files"], [{"path": "second.txt", "action": "restore"}])
            self.assertNotEqual(retry["confirm"], first["confirm"])
        result = await self.api("recovery-apply", confirm=retry["confirm"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(second.read_bytes(), b"second old")
        self.assertIsNone(self.backend.workspace.journal.recovery)
        final_state = next(
            item for item in (await self.api("state"))["servers"] if item["id"] == self.sid
        )["workspace"]
        self.assertEqual(final_state["recovery"]["count"], 0)

    async def test_recovery_progress_change_and_external_replace_require_new_preview(self):
        second = self.root / "second.txt"
        second.write_bytes(b"second old")
        self.interrupt_group({
            "hello.txt": {"before": "hello\r\n", "after": "interrupted"},
            "second.txt": {"before": "second old", "after": "second new"},
        })
        await self.api("restart")
        journal = self.backend.workspace.journal
        with journal.tree() as tree:
            original_id = tree.file_identity("hello.txt")
        outside = temporary(self)
        replacement = outside / "replacement.txt"
        replacement.write_text("interrupted", "utf-8")
        os.replace(replacement, self.root / "hello.txt")
        with journal.tree() as tree:
            self.assertNotEqual(tree.file_identity("hello.txt"), original_id)

        initial = await self.api("recovery-preview")
        journal.recovery["progress"]["second.txt"]["state"] = "restoring"
        await self.api("recovery-apply", confirm=initial["confirm"], status=409)
        journal.recovery["progress"]["second.txt"]["state"] = "applied"
        await self.api("recovery-apply", confirm=initial["confirm"], status=409)
        preview = await self.api("recovery-preview")
        self.assertEqual(
            {item["path"]: item["action"] for item in preview["files"]},
            {"hello.txt": "review", "second.txt": "restore"},
        )
        await self.api("recovery-apply", confirm=preview["confirm"], status=409)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "interrupted")
        self.assertEqual(second.read_bytes(), b"second old")
        self.assertIsNotNone(journal.recovery)

        preserved = outside / "preserved.txt"
        os.replace(self.root / "hello.txt", preserved)
        (self.root / "hello.txt").write_bytes(self.original)
        resolved = await self.api("recovery-preview")
        self.assertEqual(resolved["count"], 0)
        self.assertIn("confirm", resolved)
        result = await self.api("recovery-apply", confirm=resolved["confirm"])
        self.assertEqual(result["count"], 0)
        self.assertEqual(preserved.read_text("utf-8"), "interrupted")
        self.assertIsNone(journal.recovery)

    async def test_recovery_confirmation_rejects_path_returning_to_scope(self):
        one = self.root / "one.txt"
        empty = self.root / "empty.txt"
        one.write_bytes(b"OLD")
        self.interrupt_group({
            "one.txt": {"before": "OLD", "after": "NEW"},
            "empty.txt": {"before": None, "after": ""},
        })
        await self.api("restart")
        outside = temporary(self) / "empty.txt"
        os.replace(empty, outside)
        preview = await self.api("recovery-preview")
        self.assertEqual(preview["files"], [{"path": "one.txt", "action": "restore"}])
        os.replace(outside, empty)
        await self.api("recovery-apply", confirm=preview["confirm"], status=409)
        self.assertEqual(one.read_bytes(), b"NEW")
        self.assertTrue(empty.exists())
        self.assertEqual(empty.read_bytes(), b"")
        self.assertIsNotNone(self.backend.workspace.journal.recovery)

        retry = await self.api("recovery-preview")
        self.assertEqual(
            {item["path"]: item["action"] for item in retry["files"]},
            {"one.txt": "restore", "empty.txt": "remove"},
        )
        result = await self.api("recovery-apply", confirm=retry["confirm"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(one.read_bytes(), b"OLD")
        self.assertFalse(empty.exists())

    async def test_recovery_confirmation_rejects_review_becoming_restore(self):
        first = self.root / "one.txt"
        second = self.root / "two.txt"
        first.write_bytes(b"OLD-ONE")
        second.write_bytes(b"OLD-TWO")
        self.interrupt_group({
            "one.txt": {"before": "OLD-ONE", "after": "NEW-ONE"},
            "two.txt": {"before": "OLD-TWO", "after": "NEW-TWO"},
        })
        await self.api("restart")
        first.write_bytes(b"OTHER")
        preview = await self.api("recovery-preview")
        self.assertEqual(
            {item["path"]: item["action"] for item in preview["files"]},
            {"one.txt": "review", "two.txt": "restore"},
        )
        first.write_bytes(b"NEW-ONE")
        await self.api("recovery-apply", confirm=preview["confirm"], status=409)
        self.assertEqual(first.read_bytes(), b"NEW-ONE")
        self.assertEqual(second.read_bytes(), b"NEW-TWO")
        self.assertIsNotNone(self.backend.workspace.journal.recovery)

        retry = await self.api("recovery-preview")
        self.assertEqual(
            {item["path"]: item["action"] for item in retry["files"]},
            {"one.txt": "restore", "two.txt": "restore"},
        )
        result = await self.api("recovery-apply", confirm=retry["confirm"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(first.read_bytes(), b"OLD-ONE")
        self.assertEqual(second.read_bytes(), b"OLD-TWO")

    async def test_confirmation_expiry_for_draft_and_recovery(self):
        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="not applied")
        preview = await self.api("draft-preview", nonce=issued["nonce"])
        with patch("gateway.workspace.monotonic", return_value=10**12):
            await self.api("draft-apply", nonce=issued["nonce"], confirm=preview["confirm"], status=409)
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)

        self.interrupt_group({"hello.txt": {"before": "hello\r\n", "after": "pending"}})
        await self.api("restart")
        recovery = await self.api("recovery-preview")
        with patch("gateway.workspace.monotonic", return_value=10**12):
            await self.api("recovery-apply", confirm=recovery["confirm"], status=409)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "pending")
        self.assertIsNotNone(self.backend.workspace.journal.recovery)

    async def test_stopped_recovery_and_unreadable_reload(self):
        self.backend.spec.enabled = False
        self.store.save()
        self.interrupt_group({
            "hello.txt": {"before": "hello\r\n", "after": "stopped pending"},
            "new.txt": {"before": None, "after": "new pending"},
        })
        await self.recreate_hub()
        self.assertEqual(self.backend.state, "stopped")
        workspace = next(
            item for item in (await self.api("state"))["servers"] if item["id"] == self.sid
        )["workspace"]
        self.assertEqual(workspace["recovery"], {"active": True, "count": 2, "unreadable": False})
        preview = await self.api("recovery-preview")
        result = await self.api("recovery-apply", confirm=preview["confirm"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(self.backend.state, "stopped")
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertFalse((self.root / "new.txt").exists())

        self.interrupt_group({"hello.txt": {"before": "hello\r\n", "after": "unreadable secret"}})
        path = self.backend.workspace.journal.path
        path.write_bytes(b"broken encrypted history")
        await self.recreate_hub()
        state = await self.api("state")
        workspace = next(item for item in state["servers"] if item["id"] == self.sid)["workspace"]
        self.assertEqual(workspace["recovery"], {"active": False, "count": 0, "unreadable": True})
        self.assertNotIn("unreadable secret", str(state))
        await self.api("recovery-preview", status=409)
        await self.api("remove", status=409)
        self.assertIn(self.sid, Store(self.store.path).settings.servers)
        self.assertEqual(path.read_bytes(), b"broken encrypted history")

    async def test_remove_never_started_workspace_verifies_disk_recovery(self):
        self.backend.spec.enabled = False
        self.store.save()
        script = r'''
import os, sys
from pathlib import Path
from gateway.config import Store
from gateway.workspace.history import Journal
store = Store(Path(sys.argv[1]))
sid = sys.argv[2]
journal = Journal(store.path, sid, store.settings.servers[sid].workspace)
original_save = journal.save
def crashing_save(entries):
    original_save(entries)
    progress = entries[0].get("progress", {}) if entries and entries[0].get("pending") else {}
    if len(progress) == 2 and all(item["state"] == "applied" for item in progress.values()):
        os._exit(23)
journal.save = crashing_save
journal.commit_draft({
    "hello.txt": {"before": "hello\r\n", "after": "interrupted"},
    "new.txt": {"before": None, "after": "pending new file"},
})
'''
        completed = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", script, str(self.store.path), self.sid],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(completed.returncode, 23, completed.stderr)
        journal_path = self.backend.workspace.journal.path
        encrypted = journal_path.read_bytes()
        await self.recreate_hub()
        self.assertEqual(self.backend.state, "stopped")
        self.assertIsNone(self.backend.workspace.journal.recovery)

        blocked = await self.api("remove", status=409)
        self.assertIn("未完成", blocked["error"])
        self.assertIn(self.sid, self.hub.backends)
        self.assertIn(self.sid, Store(self.store.path).settings.servers)
        self.assertEqual(journal_path.read_bytes(), encrypted)
        self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "interrupted")
        self.assertEqual((self.root / "new.txt").read_text("utf-8"), "pending new file")

        journal_path.write_bytes(b"not a DPAPI record")
        unreadable = await self.api("remove", status=409)
        self.assertIn("无法读取", unreadable["error"])
        self.assertNotEqual(unreadable["error"], blocked["error"])
        self.assertIn(self.sid, Store(self.store.path).settings.servers)
        self.assertEqual(journal_path.read_bytes(), b"not a DPAPI record")

        other_root = temporary(self)
        other = await self.api("add-folder", id="", path=str(other_root))
        await self.api("stop", id=other["id"])
        await self.api("remove", id=other["id"])
        self.assertNotIn(other["id"], Store(self.store.path).settings.servers)

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_advanced_draft_entry_approve_progress_and_apply(self):
        from playwright.async_api import async_playwright, expect

        base = ["read_text", "write_text", "edit_text"]
        advanced_tools = [*base, "draft_status", "draft_batch"]
        await self.api("tools", allowed=base)
        await self.api("public", confirm=self.backend.allowed())
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            await expect(page.locator("#overview-pane h1")).to_be_visible()
            await page.get_by_text("兼容连接", exact=True).click()
            await expect(page.locator("[data-op=workspace-advanced-draft-link]")).to_be_enabled()
            await page.locator("[data-op=workspace-advanced-draft-link]").click()
            await expect(page.locator("#content")).to_contain_text("draft_status、draft_batch")
            async with page.expect_response("**/api/workspace-link") as pending:
                await page.get_by_role("button", name="生成批量草稿地址", exact=True).click()
            response = await pending.value
            issued = await response.json()
            self.assertEqual(response.request.post_data_json["confirm"], advanced_tools)
            self.assertEqual(response.request.post_data_json["mode"], "draft")
            self.assertIs(response.request.post_data_json["advanced"], True)
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            self.assertEqual([tool["name"] for tool in await self.list_at(url)], advanced_tools)
            await expect(page.locator("#link-approve")).to_be_visible()
            await page.locator("#link-approve").click()
            await expect(page.locator("#access-form")).to_contain_text("draft_status、draft_batch")
            async with page.expect_response("**/api/workspace-approve") as pending:
                await page.get_by_role("button", name="确认允许", exact=True).click()
            response = await pending.value
            self.assertEqual(response.request.post_data_json["confirm"], advanced_tools)
            self.assertEqual(response.request.post_data_json["mode"], "draft")
            self.assertIs(response.request.post_data_json["advanced"], True)
            self.assertEqual(response.request.post_data_json["duration"], 15)
            await expect(page.locator("body")).to_contain_text("5 个工具")

            result = await self.call_at(
                url,
                "draft_batch",
                expected_revision=0,
                operations=[
                    {"op": "write_text", "path": "hello.txt", "text": "advanced edge"},
                    {"op": "write_text", "path": "new.txt", "text": "second"},
                ],
            )
            self.assertEqual(result["revision"], 1)
            await expect(page.locator("[data-op=draft-preview]")).to_contain_text("2 个文件")
            await page.locator("[data-op=draft-preview]").click()
            await expect(page.locator("#draft-files")).to_contain_text("advanced edge")
            await expect(page.locator("#draft-files")).to_contain_text("new.txt")
            await page.get_by_role("button", name="应用全部改动", exact=True).click()
            await expect(page.locator("#toast")).to_contain_text("写入 2 个文件")
            self.assertEqual((self.root / "hello.txt").read_bytes(), b"advanced edge")
            self.assertEqual((self.root / "new.txt").read_bytes(), b"second")
            self.assertEqual(self.backend.grant.workspace_link.revision, 2)
            self.assertEqual(len(self.backend.workspace.journal.entries), 1)
            self.assertFalse(errors, errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_apply_cancel_group_history_and_narrow_scroll(self):
        from playwright.async_api import async_playwright, expect

        issued, url = await self.issue()
        long_line = "长行" + "x" * 1600
        await self.call_at(url, "write_text", path="hello.txt", text=long_line)
        await self.call_at(url, "write_text", path="empty.txt", text="")
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            await page.locator("[data-op=draft-preview]").click()
            await expect(page.locator("#draft-files")).to_contain_text("长行")
            sizing = await page.locator(".draft-diff").first.evaluate(
                "el => ({scroll: el.scrollWidth, client: el.clientWidth})"
            )
            self.assertGreater(sizing["scroll"], sizing["client"])
            self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), 360)
            if os.getenv("GATEWAY_SCREENSHOTS") == "1":
                await page.screenshot(path=str(ROOT / ".tmp" / "gw006-apply.png"), full_page=True)
            await page.get_by_role("button", name="关闭并保留草稿").click()
            self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
            self.assertFalse((self.root / "empty.txt").exists())

            await page.locator("[data-op=draft-preview]").click()
            await page.get_by_role("button", name="应用全部改动", exact=True).click()
            await expect(page.locator("#toast")).to_contain_text("写入 2 个文件")
            self.assertEqual((self.root / "hello.txt").read_text("utf-8"), long_line)
            self.assertTrue((self.root / "empty.txt").exists())
            key = self.backend.workspace.journal.entries[0]["id"]
            await page.locator("#file-history > summary").click()
            await page.locator(f"[data-op=history-preview][data-key='{key}']").click()
            await expect(page.locator("#history-files")).to_contain_text("将删除")
            await expect(page.locator("#history-files")).to_contain_text("empty.txt")
            history_sizing = await page.locator(".history-diff").first.evaluate(
                "el => ({scroll: el.scrollWidth, client: el.clientWidth})"
            )
            self.assertGreater(history_sizing["scroll"], history_sizing["client"])
            if os.getenv("GATEWAY_SCREENSHOTS") == "1":
                await page.screenshot(path=str(ROOT / ".tmp" / "gw006-history.png"), full_page=True)
            await page.get_by_role("button", name="取消", exact=True).click()
            self.assertEqual((self.root / "hello.txt").read_text("utf-8"), long_line)
            self.assertTrue((self.root / "empty.txt").exists())

            await page.locator(f"[data-op=history-preview][data-key='{key}']").click()
            await page.get_by_role("button", name="确认恢复", exact=True).click()
            await expect(page.locator("#toast")).to_contain_text("已恢复")
            self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
            self.assertFalse((self.root / "empty.txt").exists())
            self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), 360)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_recovery_cancel_pending_retry(self):
        from playwright.async_api import async_playwright, expect

        second = self.root / "second.txt"
        second.write_bytes(b"second old")
        self.interrupt_group({
            "hello.txt": {"before": "hello\r\n", "after": "first new"},
            "second.txt": {"before": "second old", "after": "second new"},
        })
        await self.api("restart")
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            await expect(page.locator("#recovery-panel")).to_contain_text("上次修改未完成")
            await page.locator("[data-op=recovery-preview]").click()
            await expect(page.locator("#recovery-files")).to_contain_text("hello.txt")
            await expect(page.locator("#recovery-files")).to_contain_text("second.txt")
            if os.getenv("GATEWAY_SCREENSHOTS") == "1":
                await page.screenshot(path=str(ROOT / ".tmp" / "gw006-recovery.png"), full_page=True)
            await page.get_by_role("button", name="取消", exact=True).click()
            self.assertEqual((self.root / "hello.txt").read_text("utf-8"), "first new")
            self.assertEqual(second.read_text("utf-8"), "second new")

            with handle(second, read=True):
                await page.locator("[data-op=recovery-preview]").click()
                await page.locator("#recovery-confirm").click()
                await expect(page.locator("#toast")).to_contain_text("未能安全恢复")
                await expect(page.locator("#recovery-panel")).to_be_visible()
                self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
                self.assertEqual(second.read_text("utf-8"), "second new")
            await page.locator("[data-op=recovery-preview]").click()
            await expect(page.locator("#recovery-files")).to_contain_text("second.txt")
            await expect(page.locator("#recovery-files")).not_to_contain_text("hello.txt")
            await page.locator("#recovery-confirm").click()
            await expect(page.locator("#recovery-panel")).to_have_count(0)
            self.assertEqual(second.read_bytes(), b"second old")
            self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), 360)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_preview_close_clears_dom_and_ignores_late_response(self):
        from playwright.async_api import async_playwright, expect

        issued, url = await self.issue()
        await self.call_at(url, "write_text", path="hello.txt", text="迟到预览正文")
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            start = page.locator("[data-op=draft-preview]")
            await start.click()
            await expect(page.locator("#draft-files")).to_contain_text("迟到预览正文")
            await page.get_by_role("button", name="关闭并保留草稿").click()
            await expect(page.locator("#dialog")).not_to_be_visible()
            await expect(page.locator("#draft-files")).to_have_count(0)
            await expect(page.locator("#content")).to_have_text("")
            await expect(start).to_be_visible()

            fetched = asyncio.Event()
            release = asyncio.Event()

            async def hold_response(route):
                response = await route.fetch()
                fetched.set()
                await release.wait()
                await route.fulfill(response=response)

            await page.route("**/api/draft-preview", hold_response)
            await start.click()
            await asyncio.wait_for(fetched.wait(), 8)
            await page.keyboard.press("Escape")
            await expect(page.locator("#dialog")).not_to_be_visible()
            release.set()
            await page.wait_for_timeout(200)
            await expect(page.locator("#dialog")).not_to_be_visible()
            await expect(page.locator("#draft-files")).to_have_count(0)
            await expect(page.locator("#content")).to_have_text("")
            await page.unroute("**/api/draft-preview", hold_response)

            replaced_fetch = asyncio.Event()
            replaced_release = asyncio.Event()

            async def hold_replaced_response(route):
                response = await route.fetch()
                replaced_fetch.set()
                await replaced_release.wait()
                await route.fulfill(response=response)

            await page.route("**/api/draft-preview", hold_replaced_response)
            await start.click()
            await asyncio.wait_for(replaced_fetch.wait(), 8)
            await page.evaluate("guide()")
            await expect(page.locator("#modal-title")).to_have_text("接入指南")
            replaced_release.set()
            await page.wait_for_timeout(200)
            await expect(page.locator("#dialog")).to_be_visible()
            await expect(page.locator("#modal-title")).to_have_text("接入指南")
            await expect(page.locator("#draft-files")).to_have_count(0)
            self.assertNotIn("迟到预览正文", await page.locator("#content").text_content())
            await page.get_by_role("button", name="关闭", exact=True).click()
            await page.unroute("**/api/draft-preview", hold_replaced_response)

            await start.click()
            await expect(page.locator("#draft-files")).to_contain_text("迟到预览正文")
            await page.evaluate(
                "Object.defineProperty(document, 'hidden', {configurable: true, value: true});"
                "document.dispatchEvent(new Event('visibilitychange'))"
            )
            await expect(page.locator("#dialog")).not_to_be_visible()
            await expect(page.locator("#draft-files")).to_have_count(0)
            await expect(page.locator("#content")).to_have_text("")
            await expect(start).to_be_visible()
            await browser.close()
    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_preview_authorization_changes_clear_content(self):
        from playwright.async_api import async_playwright, expect

        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(8500)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            for scenario in ("revoke", "replace", "expire", "disconnect"):
                issued, url = await self.issue()
                text = f"{scenario}-旧草稿正文"
                await self.call_at(url, "write_text", path="hello.txt", text=text)
                await page.reload()
                await self.expand_workspace(page)
                await page.locator("[data-op=draft-preview]").click()
                await expect(page.locator("#draft-files")).to_contain_text(text)
                if scenario == "revoke":
                    await self.api("workspace-revoke", nonce=issued["nonce"])
                elif scenario == "replace":
                    await self.api("workspace-revoke", nonce=issued["nonce"])
                    await self.issue()
                elif scenario == "expire":
                    self.backend.grant.workspace_link.expires = 0
                else:
                    self.hub.disconnect_all()
                await expect(page.locator("#dialog")).not_to_be_visible(timeout=7000)
                await expect(page.locator("#draft-files")).to_have_count(0)
                await expect(page.locator("#content")).to_have_text("")
                link = self.backend.grant and self.backend.grant.workspace_link
                if link:
                    await self.api("workspace-revoke", nonce=link.nonce)

            issued, url = await self.issue()
            await self.call_at(url, "write_text", path="hello.txt", text="撤销后才送达的正文")
            await page.reload()
            await self.expand_workspace(page)
            fetched = asyncio.Event()
            release = asyncio.Event()

            async def hold_response(route):
                response = await route.fetch()
                fetched.set()
                await release.wait()
                await route.fulfill(response=response)

            await page.route("**/api/draft-preview", hold_response)
            await page.locator("[data-op=draft-preview]").click()
            await asyncio.wait_for(fetched.wait(), 8)
            await self.api("workspace-revoke", nonce=issued["nonce"])
            release.set()
            await expect(page.locator("#dialog")).not_to_be_visible()
            await expect(page.locator("#draft-files")).to_have_count(0)
            await expect(page.locator("#content")).to_have_text("")
            self.assertNotIn("撤销后才送达的正文", await page.content())
            await browser.close()


if __name__ == "__main__":
    unittest.main()
