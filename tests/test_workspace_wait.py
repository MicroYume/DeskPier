"""Black-box approval waiting over isolated random loopback listeners."""

import asyncio
import json
import threading
from unittest.mock import patch
import os
import unittest
from contextlib import asynccontextmanager

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc
    from .test_workspace_image import make_png, url as image_url
else:
    from test_workspace_draft_mcp import WorkspaceRpc
    from test_workspace_image import make_png, url as image_url


@unittest.skipUnless(os.name == "nt", "Windows workspace")
class ApprovalWaitTests(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def issue_continuous(self, tools, *, duration=15, mode="standard"):
        """Match WorkspaceRpc.issue(mode='standard'), adding only continuous=true."""
        await self.api("tools", allowed=tools)
        await self.api("public", confirm=self.backend.allowed())
        confirmed = self.backend.workspace_link_tools(hybrid=mode == "hybrid")
        issued = await self.api(
            "workspace-link", confirm=confirmed, mode=mode, continuous=True,
        )
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        listed = await self.list_at(url)
        self.assertEqual([tool["name"] for tool in listed], confirmed)
        await self.api(
            "workspace-approve",
            nonce=issued["nonce"],
            confirm=confirmed,
            duration=duration,
            mode=mode,
        )
        return issued, url

    async def pending_id(self, task, operation):
        async def poll():
            while True:
                if task.done():
                    self.fail(f"tools/call finished before approval: {task.result()}")
                state = await self.api("state")
                server = next(item for item in state["servers"] if item["id"] == self.sid)
                matches = [
                    item for item in server["workspace"]["pending"]
                    if item["op"] == operation and item["public"]
                ]
                if matches:
                    self.assertEqual(len(matches), 1)
                    return matches[0]["id"]
                await asyncio.sleep(0.03)

        return await asyncio.wait_for(poll(), 3)

    @asynccontextmanager
    async def waiting_call(self, url, operation, **arguments):
        task = asyncio.create_task(self.call_at(url, operation, **arguments))
        try:
            key = await self.pending_id(task, operation)
            yield task, key
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def approve_shell(self, key):
        review = await self.api("review", request_id=key)
        self.assertEqual(review["diff"], "Write-Output 'sample'")
        await self.api(
            "approve-shell",
            request_id=key,
            confirm=review["confirm"],
            acknowledge=True,
            share_output=True,
        )

    async def test_legacy_link_still_returns_pending_without_continuous(self):
        _, url, _ = await self.issue(mode="standard", tools=["request_shell"])
        result = await asyncio.wait_for(
            self.call_at(url, "request_shell", command="Write-Output 'sample'"), 3,
        )
        self.assertEqual(result["status"], "pending")
        await self.api("reject", request_id=result["request_id"])

    async def test_two_shell_calls_wait_for_separate_approvals_and_read_is_not_blocked(self):
        _, url = await self.issue_continuous(["read_text", "request_shell"])
        first_key = None
        for index in range(2):
            async with self.waiting_call(
                url, "request_shell", command="Write-Output 'sample'",
            ) as (task, key):
                self.assertNotEqual(key, first_key)
                self.assertFalse(task.done())
                if index == 0:
                    read = await asyncio.wait_for(self.call_at(url, "read_text", path="hello.txt"), 3)
                    self.assertEqual(read["text"], "hello\r\n")
                    self.assertFalse(task.done())
                await self.approve_shell(key)
                result = await asyncio.wait_for(task, 3)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(result["request_id"], key)
                self.assertEqual(result["output"].strip(), "sample")
                later = await self.call_at(url, "request_status", request_id=key)
                self.assertEqual(later["status"], "completed")
                self.assertEqual(later["exit_code"], 0)
                self.assertNotIn("output", later)
                first_key = key

    async def test_rejection_completes_original_shell_call(self):
        _, url = await self.issue_continuous(["request_shell"])
        async with self.waiting_call(
            url, "request_shell", command="Write-Output 'sample'",
        ) as (task, key):
            await self.api("reject", request_id=key)
            result = await asyncio.wait_for(task, 3)
            self.assertEqual(result["status"], "rejected")
            self.assertNotIn("output", result)

    async def test_make_directory_waits_for_approval_then_reaches_disk(self):
        _, url = await self.issue_continuous(["make_directory"])
        target = self.root / "approved-dir"
        async with self.waiting_call(url, "make_directory", path=target.name) as (task, key):
            self.assertFalse(target.exists())
            review = await self.api("review", request_id=key)
            await self.api("approve", request_id=key, confirm=review["confirm"])
            result = await asyncio.wait_for(task, 3)
            self.assertEqual(result["status"], "completed")
            self.assertTrue(target.is_dir())

    async def test_revoke_while_waiting_returns_mcp_error_and_clears_pending(self):
        issued, url = await self.issue_continuous(["request_shell"])
        async with self.waiting_call(
            url, "request_shell", command="Write-Output 'sample'",
        ) as (task, key):
            await self.api("workspace-revoke", nonce=issued["nonce"])
            result = await asyncio.wait_for(task, 3)
            self.assertIn("error", result)
            state = await self.api("state")
            server = next(item for item in state["servers"] if item["id"] == self.sid)
            self.assertNotIn(key, [item["id"] for item in server["workspace"]["pending"]])

    async def elevate(self, issued):
        review = await self.api("full-review", nonce=issued["nonce"])
        self.assertEqual(review["target"], "link")
        started = await self.api("full-start", acknowledge=True, confirm=review["confirm"])
        self.assertNotIn("value", started)
        return started

    async def test_explicit_policy_and_ticket_are_required_for_one_current_link(self):
        old, _, _ = await self.issue(mode="standard", tools=["request_shell"])
        await self.api("full-review", nonce=old["nonce"], status=409)
        await self.api("workspace-revoke", nonce=old["nonce"])
        tools = self.backend.workspace_link_tools()
        for invalid in (1, "true", None):
            await self.api("workspace-link", confirm=tools, continuous=invalid, status=409)
        await self.api("review-mode", mode="full", status=409)
        issued, url = await self.issue_continuous(["request_shell"])
        await self.api("full-review", nonce=old["nonce"], status=409)
        review = await self.api("full-review", nonce=issued["nonce"])
        await self.api("workspace-revoke", nonce=issued["nonce"])
        await self.api("full-start", confirm=review["confirm"], acknowledge=True, status=409)
        await self.rpc("tools/list", url=url, status=404)
        new, endpoint = await self.issue_continuous(["request_shell"])
        grant = await self.elevate(new)
        self.assertEqual(grant["expires"], self.backend.grant.workspace_link.expires)
        await self.api("full-start", confirm=review["confirm"], acknowledge=True, status=409)
        self.backend.grant.workspace_link.expires = 0
        await self.rpc("tools/list", url=endpoint, status=404)
        self.assertEqual(self.backend.workspace.info()["review_mode"], "ask")

    async def test_slow_approval_then_status_long_poll_no_duplicate_or_lost_output(self):
        _, url = await self.issue_continuous(["request_shell"])
        with patch("gateway.workspace.WAIT_SECONDS", .12):
            pending = await self.call_at(url, "request_shell", command="Write-Output 'sample'")
        key = pending["request_id"]
        self.assertEqual(pending["status"], "pending")
        self.assertIn("request_status", pending["message"])
        task = asyncio.create_task(self.call_at(url, "request_status", request_id=key))
        async with asyncio.timeout(3):
            while key not in self.backend.workspace.waiters:
                await asyncio.sleep(.02)
        self.assertIn("error", await self.call_at(url, "request_status", request_id=key))
        await self.approve_shell(key)
        output = await asyncio.wait_for(task, 4)
        self.assertEqual(output["output"].strip(), "sample")
        self.assertNotIn("output", await self.call_at(url, "request_status", request_id=key))
        self.assertFalse(self.backend.workspace.waiters)

    async def test_disconnect_removes_unapproved_work_and_review(self):
        _, url = await self.issue_continuous(["make_directory"])
        async with self.waiting_call(url, "make_directory", path="interrupted") as (task, key):
            review = await self.api("review", request_id=key)
            task.cancel()
        async with asyncio.timeout(3):
            while key in self.backend.workspace.pending or key in self.backend.workspace.waiters:
                await asyncio.sleep(.03)
        await self.api("approve", request_id=key, confirm=review["confirm"], status=409)
        self.assertFalse((self.root / "interrupted").exists())
        self.assertFalse(self.backend.workspace.reviews)

    async def test_auto_approves_fixed_queries_not_scripts_and_keeps_pending_manual(self):
        _, url = await self.issue_continuous(["request_tool_check", "request_shell"])
        async with self.waiting_call(url, "request_shell", command="Get-Date -Format o") as (task, key):
            await self.api("review-mode", mode="auto")
            self.assertFalse(task.done())
            await self.api("reject", request_id=key)
            self.assertEqual((await task)["status"], "rejected")
        value = await self.call_at(url, "request_tool_check")
        self.assertEqual(value["status"], "completed")
        self.assertEqual(len(value["tools"]), 6)
        response = await self.call_at(url, "request_shell", command="[Environment]::Is64BitProcess")
        self.assertIn(response["output"].strip(), ("True", "False"))
        for suffix in ("; Write-Output 1", " | Out-Null", "\nWrite-Output 2"):
            async with self.waiting_call(url, "request_shell", command="Get-Date -Format o" + suffix) as (task, key):
                await self.api("reject", request_id=key)
                self.assertEqual((await task)["status"], "rejected")

    async def test_full_preserves_draft_and_read_tools_only_for_selected_link(self):
        tools = ["request_shell", "read_text", "edit_text", "write_text", "make_directory", "request_test_job"]
        (self.root / "tests").mkdir()
        issued, url = await self.issue_continuous(tools, duration="until_stop", mode="hybrid")
        before = self.backend.allowed()
        await self.call_at(url, "write_text", path="hello.txt", text="draft", expected_revision=0)
        session = await self.elevate(issued)
        self.assertIsNone(session["expires"])
        for sample in ("first", "second"):
            command = f"Write-Output '{sample}'"
            response = await asyncio.wait_for(self.call_at(url, "request_shell", command=command), 4)
            self.assertEqual(response["output"].strip(), sample)
            self.assertFalse(self.backend.workspace.pending)
        self.assertEqual((await self.call_at(url, "make_directory", path="folder"))["status"], "completed")
        self.assertTrue((self.root / "folder").is_dir())
        self.assertEqual((await self.call_at(url, "request_test_job"))["exit_code"], 5)
        ordinary = await self.rpc("tools/call", {"name": "request_shell", "arguments": {"command": "1"}}, local=True)
        manual = json.loads(ordinary["content"][0]["text"])
        self.assertEqual(manual["status"], "pending")
        await self.api("reject", request_id=manual["request_id"])
        await self.api("review-mode", mode="ask", session_id=session["session_id"])
        self.assertEqual((await self.call_at(url, "draft_status"))["revision"], 1)
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "draft")
        self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
        self.assertEqual(self.backend.allowed(), before)
        self.assertIn("error", await self.call_at(url, "request_status", request_id=response["request_id"]))
        async with self.waiting_call(url, "request_shell", command="1") as (task, key):
            await self.api("reject", request_id=key)
            self.assertEqual((await task)["status"], "rejected")

    async def test_downgrade_cancels_active_command_without_revoking_connection(self):
        issued, url = await self.issue_continuous(["read_text", "request_shell"], duration="until_stop")
        session = await self.elevate(issued)
        task = asyncio.create_task(self.call_at(url, "request_shell", command="Start-Sleep 30"))
        ws = self.backend.workspace
        async with asyncio.timeout(4):
            while not ws.job:
                await asyncio.sleep(.04)
        job = ws.job
        await self.api("review-mode", mode="auto", session_id=session["session_id"])
        self.assertIn("error", await asyncio.wait_for(task, 4))
        await asyncio.wait_for(job.task, 4)
        self.assertTrue(job.cancel.is_set())
        self.assertFalse(ws.results)
        self.assertIsNone(ws.last_shell)
        self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "hello\r\n")
        await self.elevate(issued)
        await self.api("workspace-revoke", nonce=issued["nonce"])
        self.assertEqual(ws.access.mode, "ask")
        self.assertIsNone(ws.access.session_id)

    async def test_image_still_requires_selection_and_is_consumed_once(self):
        issued, url = await self.issue_continuous(["request_image", "request_shell"])
        await self.elevate(issued)
        task = asyncio.create_task(self.rpc("tools/call", {"name": "request_image", "arguments": {}}, url=url))
        key = await self.pending_id(task, "request_image")
        review = await self.api("review", request_id=key)
        await self.api("approve-image", request_id=key, confirm=review["confirm"], image=image_url(make_png()))
        response = await asyncio.wait_for(task, 3)
        self.assertEqual(response["content"][1]["type"], "image")
        self.assertEqual((await self.call_at(url, "request_status", request_id=key))["status"], "consumed")

    async def test_grant_and_full_together_bind_one_seen_address(self):
        await self.api("tools", allowed=["request_shell"])
        await self.api("public", confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools()
        issued = await self.api("workspace-link", confirm=tools, continuous=True)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        nonce = issued["nonce"]
        await self.api("full-review", nonce=nonce, on_approve=True, status=409)
        await self.list_at(url)
        await self.api("full-review", nonce=nonce, status=409)
        data = dict(nonce=nonce, confirm=tools, duration="until_stop", acknowledge=True)
        await self.api("workspace-approve", **data, full_confirm="invalid", status=409)
        self.assertFalse(self.backend.grant.workspace_link.active)
        review = await self.api("full-review", nonce=nonce, on_approve=True)
        await self.api("full-start", confirm=review["confirm"], acknowledge=True, status=409)
        self.assertFalse(self.backend.grant.workspace_link.active)
        review = await self.api("full-review", nonce=nonce, on_approve=True)
        await self.api("workspace-approve", **data, full_confirm=review["confirm"])
        self.assertEqual(self.backend.workspace.info()["full_access_target"], "link")
        for n in range(2):
            result = await asyncio.wait_for(self.call_at(url, "request_shell", command=f"Write-Output {n}"), 4)
            self.assertEqual(result["output"].strip(), str(n))
            self.assertFalse(self.backend.workspace.pending)
        await self.api("workspace-revoke", nonce=nonce)
        fresh, _ = await self.issue_continuous(["request_shell"])
        self.assertIsNone(self.backend.workspace.access.session_id)
        self.assertNotEqual(nonce, fresh["nonce"])

    async def test_switch_local_to_gemini_confirms_only_visible_command(self):
        issued, url = await self.issue_continuous(["request_shell"])
        local_review = await self.api("full-review")
        local = await self.api("full-start", confirm=local_review["confirm"], acknowledge=True)
        opts = dict(nonce=issued["nonce"], replace_session=local["session_id"])
        async with self.waiting_call(url, "request_shell", command="Write-Output 'sample'") as (task, key):
            preview = await self.api("full-review", **opts)
            self.assertEqual(preview["command"], "Write-Output 'sample'")
            self.assertEqual(preview["request_id"], key)
            await self.api("full-start", confirm=preview["confirm"], acknowledge=True, run_request="other", status=409)
            self.assertFalse(task.done())
            self.assertTrue(self.backend.check(False, local["value"]))
            preview = await self.api("full-review", **opts)
            await self.api("full-start", confirm=preview["confirm"], acknowledge=True, run_request=key)
            self.assertEqual((await asyncio.wait_for(task, 5))["output"].strip(), "sample")
            self.assertFalse(self.backend.check(False, local["value"]))
            self.assertFalse(self.backend.workspace.pending)
        self.assertEqual((await asyncio.wait_for(self.call_at(url, "request_shell", command="Write-Output 7"), 5))["output"].strip(), "7")

    async def test_no_replay_when_pending_changes_while_full_dialog_open(self):
        issued, url = await self.issue_continuous(["request_shell"])
        async with self.waiting_call(url, "request_shell", command="Write-Output 1") as (task, key):
            preview = await self.api("full-review", nonce=issued["nonce"])
            await self.api("reject", request_id=key)
            self.assertEqual((await task)["status"], "rejected")
        async with self.waiting_call(url, "request_shell", command="Write-Output 2") as (task, new):
            await self.api("full-start", confirm=preview["confirm"], acknowledge=True, run_request=key, status=409)
            self.assertFalse(task.done())
            self.assertEqual(self.backend.workspace.access.mode, "ask")
            await self.api("reject", request_id=new)
            self.assertEqual((await task)["status"], "rejected")
        self.assertEqual((await self.api("command-list"))["rows"], [])

    async def test_grant_during_request_preparation_does_not_create_a_stale_approval(self):
        issued, url = await self.issue_continuous(["request_shell"])
        ws = self.backend.workspace
        prepare = ws.prepare
        entered, release = threading.Event(), threading.Event()

        def slow(*args):
            entered.set()
            release.wait(5)
            return prepare(*args)

        with patch.object(ws, "prepare", slow):
            task = asyncio.create_task(self.call_at(url, "request_shell", command="Write-Output 1"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                review = await self.api("full-review", nonce=issued["nonce"])
                await self.api("full-start", confirm=review["confirm"], acknowledge=True)
            finally:
                release.set()
            response = await asyncio.wait_for(task, 4)
        self.assertIn("审核方式已变化", response["error"])
        self.assertFalse(ws.pending)
        self.assertFalse(len(ws.commands))
        self.assertEqual((await self.call_at(url, "request_shell", command="Write-Output 2"))["output"].strip(), "2")

    async def test_command_history_only_in_local_admin_never_retains_output(self):
        issued, url = await self.issue_continuous(["request_shell"])
        await self.elevate(issued)
        cmd = "Write-Output ('secret-' + 'sample'); exit 7"
        value = await self.call_at(url, "request_shell", command=cmd)
        self.assertEqual(value["output"].strip(), "secret-sample")
        self.assertNotIn("secret-", str(await self.api("state")) + self.store.path.read_text("utf8"))
        self.assertNotIn("command-list", str(await self.list_at(url)))
        for op in ("command-list", "command-detail", "command-clear"):
            denied = await self.client.post(self.panel + "/api/" + op, json={"id": self.sid})
            self.assertEqual(denied.status_code, 401)
            for base, headers in ((self.edge, {"Host": "gateway.example.ts.net:8443"}), (self.local, {})):
                denied = await self.client.post(base + "/api/" + op, json={"id": self.sid}, headers=headers)
                self.assertNotIn("secret-", denied.text)
                self.assertGreaterEqual(denied.status_code, 400)
        listing = await self.api("command-list")
        row, = listing["rows"]
        self.assertEqual((row["source"], row["mode"], row["exit_code"]), ("link", "full", 7))
        self.assertNotIn("command", row)
        detail = await self.api("command-detail", request_id=row["id"])
        self.assertEqual(detail["command"], cmd)
        self.assertNotIn("secret-sample", str(detail))
        self.assertNotIn("output", detail)
        await self.api("command-clear", revision=listing["revision"]-1, status=409)
        await self.api("command-clear", revision=listing["revision"])
        await self.api("command-detail", request_id=row["id"], status=409)
        self.assertEqual((await self.api("command-list"))["rows"], [])
        await self.call_at(url, "request_shell", command="Write-Output 2")
        await self.api("restart")
        self.assertEqual((await self.api("command-list"))["rows"], [])

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_confirm_one_link_direct_output_and_return_to_ask(self):
        from playwright.async_api import async_playwright, expect
        issued, url = await self.issue_continuous(["read_text", "make_directory", "request_shell"], duration="until_stop")
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 380, "height": 800})
            page.set_default_timeout(9000)
            await page.goto(self.panel + "/#" + ticket)
            await page.locator("#folder-list .service").click()
            async with self.waiting_call(url, "request_shell", command="Write-Output 'sample'") as (task, key):
                await page.get_by_role("button", name="核对命令").click()
                await page.locator("#approve-output").click()
                self.assertEqual((await asyncio.wait_for(task, 4))["output"].strip(), "sample")
            profiles = page.locator("#ws-profiles")
            full = profiles.get_by_role("button", name="完整访问")
            await full.click()
            await expect(page.locator("#dialog")).to_contain_text("当前 Gemini 工作区连接")
            await expect(page.locator("#dialog")).to_contain_text("任何持有当前完整地址的人")
            await page.get_by_role("button", name="取消", exact=True).click()
            self.assertEqual(self.backend.workspace.access.mode, "ask")
            await full.click()
            self.assertTrue(await page.evaluate("document.body.scrollWidth <= innerWidth && dialog.scrollWidth <= dialog.clientWidth"))
            await page.locator("#full-start").click()
            await expect(page.locator("#access-alert")).to_contain_text("当前工作区连接")
            await expect(page.locator("#dialog")).not_to_be_visible()
            await expect(full).to_have_attribute("aria-pressed", "true")
            behavior = page.locator(".course .connection-behavior")
            await expect(behavior).to_contain_text("普通文件操作可直接执行")
            await expect(behavior).not_to_contain_text("后台测试")
            await expect(page.locator(".ws-perms")).to_contain_text("当前连接可直接执行已开放的文件修改")
            self.assertNotIn(issued["value"], await page.content())
            self.assertEqual((await self.call_at(url, "request_shell", command="Write-Output 123"))["output"].strip(), "123")
            await profiles.get_by_role("button", name="要求审核").click()
            await expect(page.locator("#access-alert")).to_be_hidden()
            await expect(behavior).to_contain_text("文件修改需逐条审批")
            await expect(page.locator(".ws-perms")).not_to_contain_text("当前连接可直接执行已开放的文件修改")
            self.assertEqual(self.backend.workspace.access.mode, "ask")
            self.assertTrue(self.backend.grant.workspace_link.active)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_full_setup_from_read_only_requires_each_confirmation(self):
        from playwright.async_api import async_playwright, expect
        ticket = (await self.api("ticket"))["value"]
        initial = set(self.backend.allowed())
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 360, "height": 780})
            page.set_default_timeout(8000)
            await page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value:{writeText: async () => {}}})")
            await page.goto(self.panel + "/#" + ticket)
            await page.locator("#folder-list .service").click()
            full = page.locator("#ws-profiles [data-op=full-review]")
            title = page.locator("#modal-title")
            confirm = page.locator("#confirm")
            await expect(full).to_be_enabled()
            await full.click()
            await expect(title).to_contain_text("申请终端命令")
            await expect(page.locator("#dialog")).to_contain_text("PowerShell")
            await page.locator("#content [data-op=close]").click()
            self.assertEqual(set(self.backend.allowed()), initial)
            await full.click()
            await confirm.click()
            await expect(title).to_have_text("允许 Gemini 连接？")
            self.assertIn("request_shell", self.backend.allowed())
            self.assertIsNone(self.backend.grant)
            await page.keyboard.press("Escape")
            await full.click()
            await expect(title).to_have_text("允许 Gemini 连接？")
            await confirm.click()
            await expect(title).to_have_text("生成 Gemini 连接地址？")
            self.assertIsNone(self.backend.grant.workspace_link)
            async with page.expect_response("**/api/workspace-link") as response:
                await confirm.click()
            issued = await (await response.value).json()
            url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
            await expect(page.locator("#course-progress")).to_be_visible()
            await expect(page.locator("#link-approve")).to_be_hidden()
            self.assertFalse(self.backend.grant.workspace_link.active)
            self.assertEqual(self.backend.workspace.access.mode, "ask")
            await self.list_at(url)
            await page.locator("#link-approve").click()
            await expect(page.locator("#grant-full")).to_be_checked()
            await expect(page.locator("#grant-warning")).to_be_visible()
            await expect(confirm).to_have_text("确认开启完整访问")
            self.assertTrue(await page.evaluate("document.body.scrollWidth <= innerWidth && dialog.scrollWidth <= dialog.clientWidth"))
            self.assertFalse(self.backend.grant.workspace_link.active)
            await page.locator("#access-duration").select_option("until_stop")
            await confirm.click()
            await expect(full).to_have_attribute("aria-pressed", "true")
            self.assertIsNone(self.backend.workspace.access.key)
            self.assertIsNone(self.backend.grant.workspace_link.expires)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_full_setup_detects_domain_and_preserves_oauth(self):
        from gateway.tunnel import Tunnel
        from playwright.async_api import async_playwright, expect
        await self.api("tools", allowed=["request_shell"])
        ticket = (await self.api("ticket"))["value"]
        base, self.hub.base = self.hub.base, None
        self.hub.tunnel = Tunnel(self.hub)
        with (patch("gateway.tunnel.funnel.public_base", return_value=base),
              patch("gateway.tunnel.inspect_route", return_value=True),
              patch("gateway.tunnel.Foreground") as child):
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="msedge", headless=True)
                page = await browser.new_page()
                page.set_default_timeout(8000)
                await page.goto(self.panel + "/#" + ticket)
                await page.locator("#folder-list .service").click()
                full = page.locator("[data-op=full-review]")
                await full.click()
                await expect(page.locator("#dialog")).to_contain_text("登录 Tailscale")
                await page.locator("#dialog [data-op=network]").click()
                await expect(page.locator("#modal-title")).to_have_text("连接 Gemini？")
                self.assertIsNone(self.backend.grant)
                await page.locator("#confirm").click()
                await expect(page.locator("#modal-title")).to_have_text("生成 Gemini 连接地址？")
                child.assert_not_called()
                await page.keyboard.press("Escape")
                grant = self.backend.grant
                grant.refresh = object()  # Simulate an already paired OAuth client.
                await expect(page.locator("#ws-profiles")).to_contain_text("OAuth")
                await full.click()
                await expect(page.locator("#dialog")).to_contain_text("OAuth 配对不支持完整访问")
                await expect(page.locator("#confirm")).to_have_count(0)
                self.assertIs(self.backend.grant, grant)
                self.assertIsNone(self.backend.workspace.access.key)
                self.assertEqual(self.backend.workspace.access.mode, "ask")
                await browser.close()
            self.hub.tunnel.disconnect()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_full_setup_keeps_draft_and_does_not_follow_a_replaced_link(self):
        from playwright.async_api import async_playwright, expect
        await self.api("tools", allowed=["read_text", "write_text", "edit_text", "request_shell"])
        await self.api("public", confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools(draft=True)
        issued = await self.api("workspace-link", mode="draft", confirm=tools, continuous=True)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        await self.list_at(url)
        await self.api("workspace-approve", nonce=issued["nonce"], confirm=tools, mode="draft", duration=15)
        await self.call_at(url, "write_text", path="hello.txt", text="unsaved")
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page()
            page.set_default_timeout(8000)
            await page.goto(self.panel + "/#" + ticket)
            await page.locator("#folder-list .service").click()
            full = page.locator("[data-op=full-review]")
            await full.click()
            await expect(page.locator("#dialog")).to_contain_text("当前地址没有终端工具")
            await expect(page.locator("#dialog")).to_contain_text("1 个文件差异")
            await page.keyboard.press("Escape")
            self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "unsaved")
            await full.click()
            await page.locator("#confirm").click()
            await expect(page.locator("#modal-title")).to_have_text("生成 Gemini 连接地址？")
            self.assertIsNone(self.backend.grant.workspace_link)
            self.assertEqual((self.root / "hello.txt").read_bytes(), self.original)
            await page.keyboard.press("Escape")
            tools = self.backend.workspace_link_tools()
            first = await self.api("workspace-link", confirm=tools, continuous=True)
            await expect(page.locator("#ws-profiles")).to_contain_text("等待 Gemini")
            await full.click()
            await expect(page.locator("#course-progress")).to_be_visible()
            await self.api("workspace-revoke", nonce=first["nonce"])
            other = await self.api("workspace-link", confirm=tools, continuous=True)
            await self.list_at(self.edge + "/session/" + other["value"].rsplit("/", 1)[1])
            await expect(page.locator("#dialog")).not_to_be_visible()
            await page.locator(".course [data-op=workspace-approve]").click()
            await expect(page.locator("#grant-full")).not_to_be_checked()
            self.assertEqual(self.backend.workspace.access.mode, "ask")
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_combined_grant_and_collapsible_command_history(self):
        from playwright.async_api import async_playwright, expect
        await self.api("tools", allowed=["request_shell", "read_text", "write_text", "edit_text"])
        await self.api("public", confirm=self.backend.allowed())
        tools = self.backend.workspace_link_tools(hybrid=True)
        issued = await self.api("workspace-link", mode="hybrid", confirm=tools, continuous=True)
        url = self.edge + "/session/" + issued["value"].rsplit("/", 1)[1]
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 380, "height": 800})
            page.set_default_timeout(8000)
            errors, calls = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: calls.append(request.url.split("/")[-1]))
            await page.goto(self.panel + "/#" + ticket)
            await page.locator("#folder-list .service").click()
            full = page.locator("[data-op=full-review]")
            await expect(full).to_be_enabled()
            await full.click()
            await expect(page.locator("#modal-title")).to_have_text("等待 Gemini 读取工具清单")
            await expect(page.locator("#link-approve")).to_be_hidden()
            self.assertNotIn(issued["value"], await page.content())
            self.assertFalse(self.backend.grant.workspace_link.active)
            self.assertIsNone(self.backend.workspace.access.key)
            await self.list_at(url)
            await expect(page.locator("#link-approve")).to_be_visible()
            await expect(page.locator("#dialog")).not_to_contain_text("找不到地址", use_inner_text=True)
            await page.locator("#link-approve").click()
            await expect(page.locator("#grant-full")).to_be_checked()
            await page.locator("#access-form [data-op=close]").click()
            self.assertFalse(self.backend.grant.workspace_link.active)
            await page.locator(".course [data-op=workspace-approve]").click()
            await expect(page.locator("#grant-full")).not_to_be_checked()
            await expect(page.locator("#grant-warning")).to_be_hidden()
            await page.locator("#grant-full").check()
            await page.locator("#access-duration").select_option("until_stop")
            await expect(page.locator("#grant-warning")).to_contain_text("任何持有当前完整地址的人")
            await expect(page.locator("#grant-behavior")).to_contain_text("终端命令可直接执行")
            await expect(page.locator("#confirm")).to_have_text("确认开启完整访问")
            await page.locator("#confirm").click()
            await expect(full).to_have_attribute("aria-pressed", "true")
            self.assertIsNone(self.backend.workspace.access.key)
            self.assertIsNone(self.backend.grant.workspace_link.expires)
            cmd = "Write-Output '<b>sample</b>'\n# " + "a" * 500 + " END_MARKER"
            for value in ("Write-Output 1", cmd):
                outcome = await asyncio.wait_for(self.call_at(url, "request_shell", command=value), 6)
                self.assertEqual(outcome["exit_code"], 0)
                self.assertFalse(self.backend.workspace.pending)
            history = page.locator("#command-history")
            summary = history.locator("summary")
            await expect(summary).to_contain_text("执行了 2 条指令")
            self.assertNotIn("command-list", calls)
            self.assertNotIn("<b>sample</b>", await page.content())
            await summary.click()
            rows = history.locator("[data-op=command-detail]")
            await expect(rows).to_have_count(2)
            await expect(rows.first).to_contain_text("<b>sample</b>")
            await expect(rows.first.locator("b")).to_have_count(0)
            self.assertNotIn("END_MARKER", await page.content())
            await rows.first.click()
            await expect(page.locator("#command-meta")).to_contain_text("Gemini 工作区连接 · 完整访问")
            await expect(page.locator("#command-meta")).to_contain_text("退出码 0")
            self.assertEqual(await page.locator("#command-text").text_content(), cmd)
            await expect(page.locator("#command-text b")).to_have_count(0)
            self.assertTrue(await page.evaluate("document.body.scrollWidth <= innerWidth && dialog.scrollWidth <= dialog.clientWidth"))
            await page.keyboard.press("Escape")
            await expect(page.locator("#command-text")).to_have_count(0)
            await summary.click()
            await expect(rows).to_have_count(0)
            await summary.click()
            await expect(rows).to_have_count(2)
            await history.locator("[data-op=command-clear]").click()
            await page.locator("#confirm").click()
            await expect(history).to_have_count(0)
            self.assertEqual((await self.api("command-list"))["rows"], [])
            self.assertFalse(errors)
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_move_local_access_to_the_visible_public_command(self):
        from playwright.async_api import async_playwright, expect
        _, url = await self.issue_continuous(["request_shell"])
        local_review = await self.api("full-review")
        await self.api("full-start", confirm=local_review["confirm"], acknowledge=True)
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 380, "height": 800})
            page.set_default_timeout(8000)
            await page.goto(self.panel + "/#" + ticket)
            await page.locator("#folder-list .service").click()
            await expect(page.locator("#access-alert")).to_contain_text("仅本机")
            await expect(page.locator("[data-op=full-review]")).to_have_attribute("aria-pressed", "false")
            cmd = "Write-Output '<b>visible</b>'"
            async with self.waiting_call(url, "request_shell", command=cmd) as (task, key):
                await page.locator("[data-op=grant-command]").click()
                await expect(page.locator("#dialog")).to_contain_text("原本机专用密钥立即失效")
                await expect(page.locator("#grant-script b")).to_have_count(0)
                self.assertEqual(await page.locator("#grant-script").text_content(), cmd)
                await page.locator("#full-start").click()
                self.assertEqual((await asyncio.wait_for(task, 5))["output"].strip(), "<b>visible</b>")
            await expect(page.locator("#grant-script")).to_have_count(0)
            await expect(page.locator("#access-alert")).to_contain_text("当前工作区连接")
            self.assertIsNone(self.backend.workspace.access.key)
            self.assertEqual((await self.call_at(url, "request_shell", command="Write-Output 8"))["output"].strip(), "8")
            await browser.close()


if __name__ == "__main__":
    unittest.main()
