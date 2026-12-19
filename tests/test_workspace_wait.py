"""Black-box approval waiting over isolated random loopback listeners."""

import asyncio
import base64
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

    async def test_image_approval_short_polls_reuse_id(self):
        from gateway.workspace import WAIT_SECONDS
        self.assertGreaterEqual(WAIT_SECONDS, 10)
        self.assertLessEqual(WAIT_SECONDS, 15)
        _, url = await self.issue_continuous(["request_image"])
        with patch("gateway.workspace.WAIT_SECONDS", .08):
            first = await self.call_at(url, "request_image")
            key = first["request_id"]
            for _ in range(3):
                reply = await self.call_at(url, "request_status", request_id=key)
                self.assertEqual((reply["status"], reply["request_id"]), ("pending", key))
                self.assertEqual(list(self.backend.workspace.pending), [key])
        await self.api("reject", request_id=key)
        self.assertEqual((await self.call_at(url, "request_status", request_id=key))["status"], "rejected")

    async def test_command_unicode_limits_and_specific_failures(self):
        issued, url = await self.issue_continuous(["request_shell"])
        await self.elevate(issued)
        command = "#" + "界" * 3100 + "\r\n\tWrite-Output '中文'"
        result = await self.call_at(url, "request_shell", command=command)
        self.assertEqual(result.get("output", "").strip(), "中文", result)
        limit = next(t for t in await self.list_at(url) if t["name"] == "request_shell")["inputSchema"]["properties"]["command"]["maxLength"]
        self.assertEqual(limit, 8192)
        script = "Write-Output 'OK' #"
        result = await self.call_at(url, "request_shell", command=script.ljust(limit, "界"))
        self.assertEqual(result.get("output", "").strip(), "OK", result)
        for invalid, reason in [("敏" * (limit + 1), "8193"), ("PRIVATE\rXYZ", "U+000D"), ("PRIVATE\u200b", "U+200B")]:
            error = (await self.call_at(url, "request_shell", command=invalid))["error"]
            self.assertIn(reason, error)
            self.assertIn(str(limit), error)
            self.assertNotIn("PRIVATE", error)
            self.assertNotIn("敏", error)
        self.assertFalse(self.backend.workspace.pending)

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

    async def screen_setup(self, *, mode="standard"):
        tools = ["read_text", "request_shell", "request_screenshot", "request_image"]
        if mode == "hybrid":
            tools.extend(["edit_text", "write_text"])
        issued, url = await self.issue_continuous(tools, mode=mode)
        session = await self.elevate(issued)
        return url, dict(nonce=issued["nonce"], session_id=session["session_id"], acknowledge=True)

    def request_frame(self, url, **arguments):
        return asyncio.create_task(self.rpc("tools/call", {"name": "request_screenshot", "arguments": arguments}, url=url))

    async def claim_frame(self, share):
        return (await asyncio.wait_for(self.api("screen-next", **share), 3))["request_id"]

    async def test_screen_live_fresh_frames_direct_no_cache_or_other_client(self):
        url, settings = await self.screen_setup(mode="hybrid")
        ws = self.backend.workspace
        share = await self.api("screen-start", **settings)
        public_list = await self.list_at(url)
        self.assertIn("无需逐张审批", next(t for t in public_list if t["name"] == "request_screenshot")["description"])
        self.assertNotIn(share["share_id"], str(public_list))
        self.assertIn("error", await self.call_at(url, "request_screenshot", path="outside"))
        local = await self.rpc("tools/call", {"name": "request_screenshot", "arguments": {}}, local=True)
        approval = json.loads(local["content"][0]["text"])
        self.assertEqual(approval["status"], "pending")
        await self.api("reject", request_id=approval["request_id"])
        old_results = dict(ws.results)
        previous_key = None
        for number in (1, 2):
            task = self.request_frame(url)
            key = await self.claim_frame(share)
            self.assertNotEqual(previous_key, key)
            self.assertFalse(ws.pending)
            self.assertEqual((await self.call_at(url, "read_text", path="hello.txt"))["text"], "hello\r\n")
            self.assertIn("error", await self.call_at(url, "request_screenshot"))
            width = 220 + number
            raw = b"".join(b"\x00" + os.urandom(4 * width) for _ in range(110))
            clean = make_png(width, 110, raw=raw)
            image = image_url(make_png(width, 110, raw=raw, after=((b"tEXt", b"PRIVATE_META"),)))
            self.assertGreater(len(image), 65536)  # Exercise the panel's separate image body limit.
            stale = await self.api("screen-frame", **share, request_id=previous_key, image=image)
            self.assertFalse(stale["accepted"])
            self.assertTrue((await self.api("screen-frame", **share, request_id=key, image=image))["accepted"])
            response = await asyncio.wait_for(task, 3)
            self.assertEqual([block["type"] for block in response["content"]], ["image", "text"])
            picture, text = response["content"]
            self.assertEqual(json.loads(text["text"]), {"status": "completed", "width": width, "height": 110})
            self.assertEqual(picture["mimeType"], "image/png")
            self.assertEqual(base64.b64decode(picture["data"]), clean)
            self.assertFalse((await self.api("screen-frame", **share, request_id=key, image=image))["accepted"])
            state = await self.api("state")
            snapshot = next(b for b in state["servers"] if b["id"] == self.sid)["workspace"]
            self.assertEqual(snapshot["screen_share"], {"id": share["share_id"], "count": number})
            self.assertNotIn(key, str(state))
            self.assertNotIn(picture["data"][:120], str(state))
            self.assertIsNone(ws.shared_image)
            self.assertIsNone(ws.screen.pending)
            self.assertEqual(ws.results, old_results)
            previous_key = key
        async with self.waiting_call(url, "request_image") as (manual, key):
            await self.api("reject", request_id=key)
            self.assertEqual((await manual)["status"], "rejected")
        await self.api("screen-stop", **share)
        async with self.waiting_call(url, "request_screenshot") as (manual, key):
            await self.api("reject", request_id=key)
            self.assertEqual((await manual)["status"], "rejected")

    async def test_screen_first_block_full_size_pure_png_and_format_scope(self):
        url, settings = await self.screen_setup(mode="hybrid")
        listing = next(t for t in await self.list_at(url) if t["name"] == "request_screenshot")
        self.assertEqual(listing["inputSchema"]["required"], [])
        self.assertCountEqual(listing["inputSchema"]["properties"]["format"]["enum"], ["image", "preview", "ocr"])
        local = (await self.rpc("tools/list", local=True))["tools"]
        self.assertEqual(next(t for t in local if t["name"] == "request_screenshot")["inputSchema"]["properties"], {})
        self.assertIn("error", await self.call_at(url, "request_screenshot", format="ocr"))
        self.assertFalse(self.backend.workspace.pending)
        share = await self.api("screen-start", **settings)
        for args in ({"format": 1}, {"format": "url"}, {"format": "ocr", "path": "secret"}):
            self.assertIn("error", await self.call_at(url, "request_screenshot", **args))
        other = await self.rpc("tools/call", {"name": "request_screenshot", "arguments": {"format": "ocr"}}, local=True)
        self.assertTrue(other["isError"])
        self.assertFalse(self.backend.workspace.pending)
        self.assertIsNone(self.backend.workspace.screen.pending)
        # A first-block-only reader must get the PNG, even at video-window size.
        width, height = 1600, 717
        raw = b"".join(b"\x00" + (os.urandom(4 * width) if y % 4 == 0 else b"\xff" * (4 * width))
                       for y in range(height))
        full = make_png(width, height, raw=raw)
        self.assertGreater(len(full), 1024 * 1024)
        for args in ({}, {"format": "image"}, {"format": "preview"}):
            task = self.request_frame(url, **args)
            claim = await asyncio.wait_for(self.api("screen-next", **share), 3)
            small = args.get("format") == "preview"
            self.assertEqual(claim.get("preview", False), small)
            png = make_png(120, 60) if small else full
            await self.api("screen-frame", **share, request_id=claim["request_id"], image=image_url(png))
            response = await asyncio.wait_for(task, 4)
            self.assertFalse(response.get("isError"))
            self.assertNotIn("structuredContent", response)
            self.assertEqual([b["type"] for b in response["content"]], ["image"] if args else ["image", "text"])
            first = response["content"][0]
            self.assertEqual(set(first), {"type", "data", "mimeType"})
            self.assertEqual(first["mimeType"], "image/png")
            self.assertTrue(base64.b64decode(first["data"], validate=True) == png)
        self.assertEqual(self.backend.workspace.screen.count, 3)

    async def test_attachment_only_for_successful_default_screenshot_with_local_opt_in(self):
        url, settings = await self.screen_setup()
        share = await self.api("screen-start", **settings)
        self.assertEqual(await self.api("screen-check", **share), {})
        for fmt, attach in [(None, False), ("ocr", True), ("image", True), ("preview", True), (None, True)]:
            with patch("gateway.workspace.screen.read_ocr", return_value="text"):
                task = self.request_frame(url, **({"format": fmt} if fmt else {}))
                key = await self.claim_frame(share)
                reply = await self.api("screen-frame", **share, request_id=key, image=image_url(make_png()),
                                       attachment=attach)
                self.assertTrue(reply["accepted"])
                result = await asyncio.wait_for(task, 3)
                self.assertFalse(result.get("isError"))
                if attach and not fmt:
                    self.assertEqual(reply.get("attachment"), result["content"][0]["data"])
                else:
                    self.assertNotIn("attachment", reply)
                late = await self.api("screen-frame", **share, request_id=key, image=image_url(make_png()), attachment=True)
                self.assertEqual(late, {"accepted": False})
        await self.api("screen-stop", **share)
        await self.api("screen-check", **share, status=409)

    async def test_screen_ocr_text_only_and_revoke_mid_recognition(self):
        url, settings = await self.screen_setup()
        share = await self.api("screen-start", **settings)
        ws = self.backend.workspace
        clean = make_png()
        secret = "PRIVATE_CAPTION"
        entered, release = threading.Event(), threading.Event()

        def recognize(data):
            self.assertEqual(base64.b64decode(data, validate=True), clean)
            entered.set()
            release.wait(4)
            return secret

        with patch("gateway.workspace.screen.read_ocr", recognize):
            for stop in (False, True):
                entered.clear()
                release.clear()
                task = self.request_frame(url, format="ocr")
                key = await self.claim_frame(share)
                png = make_png(after=((b"tEXt", b"PRIVATE_META"),))
                await self.api("screen-frame", **share, request_id=key, image=image_url(png))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertIn("error", await self.call_at(url, "request_screenshot"))
                    if stop:
                        await self.api("screen-stop", **share)
                finally:
                    release.set()
                response = await asyncio.wait_for(task, 3)
                self.assertEqual([b["type"] for b in response["content"]], ["text"])
                self.assertNotIn("PRIVATE_META", str(response))
                if stop:
                    self.assertTrue(response["isError"])
                    self.assertNotIn(secret, str(response))
                else:
                    text = json.loads(response["content"][0]["text"])
                    self.assertEqual((text["status"], text["ocr_text"]), ("completed", secret))
                    self.assertNotIn("data", text)
                self.assertNotIn(secret, str(await self.api("state")))
                self.assertFalse(ws.results)

    async def test_ocr_removes_only_visual_noise(self):
        from gateway.workspace.ocr import clean_lines
        self.assertEqual(clean_lines("一 键 打 通\n本 机 直 连 Gemini\n《 ℃ ℃\n〔 囗\n中\n1080p\nC++\n0\n"),
                         "一键打通\n本机直连 Gemini\n中\n1080p\nC++\n0")

    async def test_screen_manual_continuous_returns_png_first_then_consumed(self):
        _, url = await self.issue_continuous(["request_screenshot"])
        task = self.request_frame(url)
        key = await self.pending_id(task, "request_screenshot")
        review = await self.api("review", request_id=key)
        await self.api("approve-image", request_id=key, confirm=review["confirm"], image=image_url(make_png()))
        response = await asyncio.wait_for(task, 3)
        self.assertEqual([b["type"] for b in response["content"]], ["image", "text"])
        self.assertEqual(base64.b64decode(response["content"][0]["data"], validate=True), make_png())
        self.assertEqual((await self.call_at(url, "request_status", request_id=key))["status"], "consumed")

    async def test_screen_ocr_timeout_truncation_blank_and_stale_preview(self):
        import subprocess
        from gateway.workspace.ocr import OCR_ERROR, OCR_LIMIT

        url, settings = await self.screen_setup()
        share = await self.api("screen-start", **settings)
        ws = self.backend.workspace

        async def capture(fmt, png):
            task = self.request_frame(url, format=fmt)
            key = await self.claim_frame(share)
            await self.api("screen-frame", **share, request_id=key, image=image_url(png))
            reply = await asyncio.wait_for(task, 3)
            self.assertIsNone(ws.screen.pending)
            self.assertEqual([b["type"] for b in reply["content"]], ["text"])
            return reply

        # An outdated panel might return an unscaled frame. Do not send a large
        # response to a caller that explicitly requested a small one.
        stale = await capture("preview", make_png(513, 20))
        self.assertTrue(stale["isError"])
        marker = "PRIVATE_OCR_DATA"
        with patch("gateway.workspace.ocr.subprocess.run", side_effect=subprocess.TimeoutExpired(marker, 6)) as run:
            reply = await capture("ocr", make_png())
            self.assertTrue(reply["isError"])
            self.assertIn(OCR_ERROR, reply["content"][0]["text"])
            self.assertNotIn(marker, str(reply))
            args, kwargs = run.call_args
            self.assertTrue(kwargs["timeout"] <= 6)
            self.assertEqual(base64.b64decode(kwargs["input"], validate=True), make_png())
            self.assertNotIn(kwargs["input"].decode("ascii"), str((args, kwargs["env"])))
        for sample in ("", "文" * OCR_LIMIT + marker):
            with patch("gateway.workspace.screen.read_ocr", return_value=sample):
                reply = await capture("ocr", make_png())
                content = json.loads(reply["content"][0]["text"])
                self.assertEqual(content["ocr_text"], sample[:OCR_LIMIT])
                self.assertEqual(content["truncated"], len(sample) > OCR_LIMIT)
                self.assertNotIn(marker, str(reply))
        self.assertFalse(ws.results)
        self.assertNotIn(marker, str(await self.api("state")))

    async def test_screen_resume_after_the_picker_outlasts_the_first_call(self):
        url, settings = await self.screen_setup()
        with patch("gateway.workspace.WAIT_SECONDS", .1):
            pending = await self.call_at(url, "request_screenshot")
        self.assertEqual(pending["status"], "pending")
        key = pending["request_id"]
        share = await self.api("screen-start", **settings)
        self.assertIsNone(self.backend.workspace.screen.pending)
        resume = asyncio.create_task(self.rpc("tools/call", {
            "name": "request_status", "arguments": {"request_id": key},
        }, url=url))
        frame = await self.claim_frame(share)
        await self.api("screen-frame", **share, request_id=frame, image=image_url(make_png()))
        response = await asyncio.wait_for(resume, 3)
        self.assertEqual(response["content"][0]["type"], "image")
        self.assertNotIn(key, self.backend.workspace.pending)
        self.assertIn("error", await self.call_at(url, "request_status", request_id=key))
        self.assertIsNone(self.backend.workspace.screen.pending)

    async def test_screen_requires_tool_full_session_and_explicit_source(self):
        issued, _ = await self.issue_continuous(["request_shell"])
        session = await self.elevate(issued)
        await self.api("screen-start", nonce=issued["nonce"], session_id=session["session_id"], acknowledge=True, status=409)
        await self.api("workspace-revoke", nonce=issued["nonce"])
        url, settings = await self.screen_setup()
        for invalid in ({"nonce": "old"}, {"session_id": "old"}, {"acknowledge": 1}):
            await self.api("screen-start", status=409, **{**settings, **invalid})
        share = await self.api("screen-start", **settings)
        await self.api("screen-start", **settings, status=409)
        await self.api("screen-stop", **share)
        current = await self.api("screen-start", **settings)
        self.assertNotEqual(share, current)
        for operation in ("screen-stop", "screen-next", "screen-frame", "screen-check"):
            await self.api(operation, status=409, **share)
        task = self.request_frame(url)
        key = await self.claim_frame(current)
        await self.api("review-mode", mode="auto", session_id=settings["session_id"])
        self.assertTrue((await asyncio.wait_for(task, 3))["isError"])
        await self.api("screen-frame", **current, request_id=key, image=image_url(make_png()), status=409)
        await self.api("screen-start", status=409, **settings)
        self.assertIsNone(self.backend.workspace.screen)

    async def test_screen_disconnect_timeout_lease_and_revoke_while_validating(self):
        url, settings = await self.screen_setup()
        ws = self.backend.workspace
        with patch("gateway.workspace.screen.LEASE", .25):
            share = await self.api("screen-start", **settings)
            self.assertTrue((await asyncio.wait_for(self.request_frame(url), 3))["isError"])
            self.assertIsNone(ws.screen)
        share = await self.api("screen-start", **settings)
        with patch("gateway.workspace.screen.FRAME_TIMEOUT", .2):
            self.assertTrue((await asyncio.wait_for(self.request_frame(url), 3))["isError"])
            self.assertIsNone(ws.screen.pending)
        task = self.request_frame(url)
        key = await self.claim_frame(share)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with asyncio.timeout(3):
            while ws.screen.pending:
                await asyncio.sleep(.02)
        self.assertFalse((await self.api("screen-frame", **share, request_id=key, image=image_url(make_png())))["accepted"])
        from gateway.workspace.image import validate_png
        inside, release = threading.Event(), threading.Event()

        def slow(value):
            inside.set()
            release.wait(3)
            return validate_png(value)

        task = self.request_frame(url)
        key = await self.claim_frame(share)
        with patch("gateway.workspace.screen.validate_png", slow):
            upload = asyncio.create_task(self.api("screen-frame", **share, request_id=key, image=image_url(make_png()), attachment=True, status=409))
            try:
                self.assertTrue(await asyncio.to_thread(inside.wait, 2))
                await self.api("workspace-revoke", nonce=settings["nonce"])
            finally:
                release.set()
            await asyncio.wait_for(upload, 3)
        response = await asyncio.wait_for(task, 3)
        self.assertTrue(response["isError"])
        self.assertFalse(any(block["type"] == "image" for block in response["content"]))
        self.assertIsNone(ws.screen)

    async def test_screen_bad_frame_and_expired_link_never_publish(self):
        url, settings = await self.screen_setup()
        for expire in (False, True):
            share = await self.api("screen-start", **settings)
            task = self.request_frame(url)
            key = await self.claim_frame(share)
            if expire:
                self.backend.grant.workspace_link.expires = 0
            await self.api("screen-frame", **share, request_id=key, image=image_url(make_png()) if expire else "bad", status=409)
            self.assertTrue((await asyncio.wait_for(task, 3))["isError"])
            self.assertIsNone(self.backend.workspace.screen)

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_extension_attaches_same_pixels_only_to_confirmed_chat(self):
        from pathlib import Path
        import tempfile
        from playwright.async_api import async_playwright, expect

        # Playwright cannot click a browser toolbar. Only the throwaway copy has
        # two test host grants, replacing activeTab, and a randomized panel port.
        source = Path(__file__).resolve().parents[1] / "extension"
        manifest = json.loads((source / "manifest.json").read_text("utf-8"))
        self.assertEqual(set(manifest["permissions"]), {"activeTab", "scripting", "storage"})
        self.assertNotIn("host_permissions", manifest)
        self.assertNotIn("content_scripts", manifest)
        self.assertNotIn("externally_connectable", manifest)
        manifest["host_permissions"] = ["http://127.0.0.1/*", "https://gemini.google.com/*"]
        url, settings = await self.screen_setup()
        ticket = (await self.api("ticket"))["value"]
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp) / "bridge"
            ext.mkdir()
            (ext / "manifest.json").write_text(json.dumps(manifest), "utf-8")
            for name in source.glob("*.js"):
                body = name.read_text("utf-8").replace("http://127.0.0.1:18767", self.panel)
                (ext / name.name).write_text(body, "utf-8")
            async with async_playwright() as pw:
                ctx = await pw.chromium.launch_persistent_context(
                    str(Path(tmp) / "profile"), channel="msedge", headless=True,
                    args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                          "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
                try:
                    async def isolate(route):
                        if route.request.url.startswith(self.panel + "/"):
                            return await route.continue_()
                        if route.request.url == "https://gemini.google.com/app/mock":
                            return await route.fulfill(content_type="text/html", body="""<!doctype html>
                              <input-area-v2><rich-textarea><div class="ql-editor" contenteditable="true"></div>
                              </rich-textarea><button>Send</button></input-area-v2><script>
                              window.files=[]; window.sent=false;
                              document.querySelector('button').onclick=()=>window.sent=true;
                              document.querySelector('.ql-editor').onpaste=async e=>{
                                e.preventDefault(); const f=e.clipboardData.files[0];
                                const bytes=new Uint8Array(await f.arrayBuffer());
                                files.push([f.type,btoa(Array.from(bytes, b=>String.fromCharCode(b)).join(''))]);
                              };</script>""")
                        await route.abort()
                    await ctx.route("**/*", isolate)
                    worker = ctx.service_workers[0] if ctx.service_workers else await ctx.wait_for_event("serviceworker", timeout=8000)
                    async def select(origin):
                        await worker.evaluate("""async origin => {
                          const tab=(await chrome.tabs.query({})).find(t=>t.url?.startsWith(origin));
                          await selectTab(tab);
                        }""", origin)
                    chat = await ctx.new_page()
                    await chat.goto("https://gemini.google.com/app/mock")
                    await select("https://gemini.google.com/")
                    page = ctx.pages[0]
                    await page.bring_to_front()
                    await page.add_init_script("""Object.defineProperty(navigator.mediaDevices,'getDisplayMedia',{value:async()=>{
                      const c=document.createElement('canvas'); c.width=120; c.height=70;
                      const s=c.captureStream(10), track=s.getVideoTracks()[0];
                      track.getSettings=()=>({displaySurface:'window'});
                      setInterval(()=>{const g=c.getContext('2d');g.fillStyle='#fa3200';g.fillRect(0,0,50,70);},40);
                      return s;
                    }});""")
                    await page.goto(self.panel + "/#" + ticket)
                    await self.expand_workspace(page)
                    await page.locator('#service-sections [data-op="screen-start"]').click()
                    await expect(page.locator('[data-op="screen-copy"]')).to_be_visible()
                    await select(self.panel)
                    pair = page.locator('[data-op="screen-pair"]')
                    await expect(pair).to_have_text("开启自动附图")
                    await self.request_frame(url)
                    self.assertEqual(await chat.evaluate("files.length"), 0)
                    await pair.click()
                    await expect(pair).to_have_text("关闭自动附图")
                    await self.request_frame(url, format="preview")
                    response = await self.request_frame(url)
                    await chat.wait_for_function("files.length > 0", timeout=4500)
                    self.assertTrue(await chat.evaluate("data=>files.length===1 && files[0][0]==='image/png' && files[0][1]===data", response["content"][0]["data"]))
                    await chat.locator('.ql-editor').fill('unsent draft')
                    await self.request_frame(url)
                    await expect(page.locator('#access-alert')).to_contain_text('未附图')
                    await expect(chat.locator('.ql-editor')).to_have_text('unsent draft')
                    # A composer with an explicit file drop zone must receive a
                    # single file via drop, never a second copy via paste.
                    await chat.locator('.ql-editor').fill('')
                    await chat.evaluate("""() => {
                      const area = document.querySelector('input-area-v2');
                      area.setAttribute('xap-dropzone',''); window.dragSteps=[];
                      for(const type of ['dragenter','dragover','drop']) area.addEventListener(type, async e=>{
                        e.preventDefault(); dragSteps.push(type);
                        if (type !== 'drop') return;
                        const f=e.dataTransfer.files[0]; const reader=new FileReader();
                        reader.onload=()=>files.push([f.type, reader.result.split(',')[1]]);
                        reader.readAsDataURL(f);
                      });
                    }""")
                    other = await self.request_frame(url)
                    await chat.wait_for_function("files.length>1", timeout=4500)
                    self.assertEqual(await chat.evaluate("dragSteps"), ["dragenter", "dragover", "drop"])
                    self.assertTrue(await chat.evaluate("data=>files.length===2 && files[1][0]==='image/png' && files[1][1]===data", other["content"][0]["data"]))
                    await chat.evaluate("history.pushState({}, '', '/app/other')")
                    await chat.locator('.ql-editor').fill('')
                    await self.request_frame(url)
                    await expect(pair).to_have_count(0)
                    self.assertEqual(await chat.evaluate("[files.length, sent]"), [2, False])
                    await page.locator('[data-op="screen-stop"]').click()
                    await expect(page.locator('[data-op="screen-copy"]')).to_have_count(0)
                finally:
                    await ctx.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_vision_and_screenshot_prompts_are_distinct_on_one_link(self):
        from playwright.async_api import async_playwright, expect

        issued, _ = await self.issue_continuous(["request_screenshot", "vision_probe"])
        ticket = (await self.api("ticket"))["value"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 320, "height": 780})
            page.set_default_timeout(5000)
            await page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value:{
                writeText:async text=>{window.copied=text}}})""")
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            panel = page.locator("#vision-trial")
            trial = panel.get_by_role("button", name="复制图传盲测提示词")
            screen = page.get_by_role("button", name="复制窗口截图提示词")
            await expect(panel).to_contain_text("图传盲测 · 已就绪")
            await screen.click()
            prompt = await page.evaluate("window.copied")
            self.assertIn("request_screenshot", prompt)
            self.assertNotIn("vision_probe", prompt)
            await trial.click()
            prompt = await page.evaluate("window.copied")
            self.assertIn("vision_probe", prompt)
            self.assertNotIn("request_screenshot", prompt)
            self.assertNotIn(issued["value"], prompt)
            self.assertFalse(self.backend.workspace.vision.cards)
            self.assertIsNone(self.backend.workspace.screen)
            self.assertTrue(await page.evaluate("document.body.scrollWidth <= innerWidth"))
            await self.api("workspace-revoke", nonce=issued["nonce"])
            await expect(trial).to_have_count(0)
            await expect(screen).to_have_count(0)
            await expect(panel).to_contain_text("等待连接")
            await browser.close()

    @unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
    async def test_edge_screen_pick_once_live_call_background_stop_and_revoke(self):
        from playwright.async_api import async_playwright, expect

        url, settings = await self.screen_setup()
        ticket = (await self.api("ticket"))["value"]
        ws = self.backend.workspace
        errors = []

        async def wait_for(predicate):
            # Poll outside the page: the panel forbids eval from injected timers.
            async with asyncio.timeout(4):
                while not await page.evaluate(predicate):
                    await asyncio.sleep(.04)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 320, "height": 780})
            page.set_default_timeout(7000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            await page.add_init_script("""
                window.picks = 0;
                window.surface = 'window';
                window.color = 'green';
                Object.defineProperty(navigator.mediaDevices, 'getDisplayMedia', {value: async opts => {
                  if (opts.audio !== false || opts.monitorTypeSurfaces !== 'exclude' ||
                      opts.surfaceSwitching !== 'exclude' || !navigator.userActivation.isActive) throw Error('picker');
                  window.picks++;
                  const canvas = document.createElement('canvas');
                  canvas.width = 1600; canvas.height = 717;
                  const ctx = canvas.getContext('2d');
                  const stream = canvas.captureStream(15);
                  const track = window.testTrack = stream.getVideoTracks()[0];
                  track.getSettings = () => ({displaySurface: window.surface});
                  const timer = setInterval(() => {
                    if (track.readyState === 'ended') return clearInterval(timer);
                    ctx.fillStyle = window.color;
                    ctx.fillRect(0, 0, canvas.width, canvas.height);
                  }, 50);
                  return stream;
                }});
            """)
            await page.goto(self.panel + "/#" + ticket)
            await self.expand_workspace(page)
            start = page.locator('#service-sections [data-op="screen-start"]')
            stop = page.locator('#access-alert [data-op="screen-stop"]')
            await expect(start).to_be_visible()
            await expect(page.get_by_role("button", name="复制窗口截图提示词")).to_be_visible()
            await expect(page.get_by_role("button", name="复制图传盲测提示词")).to_have_count(0)
            await expect(page.locator('#vision-trial')).to_contain_text('当前连接未开启')
            await page.evaluate("window.surface = 'monitor'")
            await start.click()
            await wait_for("window.testTrack?.readyState === 'ended'")
            self.assertIsNone(ws.screen)
            await page.evaluate("window.surface = 'window'; window.picks = 0")
            first = self.request_frame(url)
            key = await self.pending_id(first, "request_screenshot")
            await page.get_by_role("button", name="选择截屏来源").click()
            await page.locator('#dialog [data-op="screen-start"]').click()
            picture = (await asyncio.wait_for(first, 8))["content"][0]
            self.assertEqual(picture["mimeType"], "image/png")
            self.assertNotIn(key, ws.reviews)
            await expect(stop).to_be_visible()
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            await page.evaluate("""() => {
              window.color = 'red';
              Object.defineProperty(document, 'hidden', {value: true, configurable: true});
            }""")
            await page.wait_for_timeout(230)
            second = (await asyncio.wait_for(self.request_frame(url), 8))["content"][0]
            self.assertNotEqual(picture["data"], second["data"])
            self.assertEqual(await page.evaluate('[window.picks, testTrack.readyState]'), [1, "live"])
            self.assertFalse(ws.pending)
            self.assertFalse(ws.results)
            await page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
            await expect(page.locator("#access-alert")).to_contain_text("已按需截图 2 次")
            await expect(page.locator('#vision-trial')).to_contain_text('窗口截图不会触发盲测')
            await expect(page.locator('#vision-trial')).not_to_contain_text('收到 GET')
            # The clipboard is a test double, never the machine's real clipboard.
            await page.evaluate("""() => {
              Object.defineProperty(navigator, 'clipboard', {value: {write: async items => {
                if (!navigator.userActivation.isActive) throw Error('not a click');
                const blob = await items[0].getType('image/png');
                const bitmap = await createImageBitmap(blob);
                window.clipSize = [bitmap.width, bitmap.height]; bitmap.close();
              }}});
            }""")
            await page.get_by_role("button", name="复制当前画面").click()
            await wait_for("window.clipSize")
            self.assertEqual(await page.evaluate("clipSize"), [1600, 717])
            self.assertEqual(ws.screen.count, 2)
            self.assertTrue(await page.evaluate('document.body.scrollWidth <= innerWidth'))
            preview = await asyncio.wait_for(self.request_frame(url, format="preview"), 8)
            self.assertEqual([b["type"] for b in preview["content"]], ["image"])
            png = base64.b64decode(preview["content"][0]["data"], validate=True)
            self.assertLessEqual(len(png), 128 * 1024)
            self.assertEqual(int.from_bytes(png[16:20], "big"), 512)
            self.assertEqual(int.from_bytes(png[20:24], "big"), 229)
            # Stop while a grab is blocked. A late bitmap must be discarded.
            await page.evaluate("""() => {
              window.ImageCapture = class {
                grabFrame() { return new Promise(resolve => { window.finishGrab = resolve; }); }
              };
            }""")
            interrupted = self.request_frame(url)
            await wait_for("typeof window.finishGrab === 'function'")
            await stop.click()
            self.assertTrue((await asyncio.wait_for(interrupted, 3))["isError"])
            await page.evaluate("finishGrab({close: () => { window.discarded = true; }})")
            await wait_for("window.discarded")
            await expect(page.get_by_role("button", name="复制当前画面")).to_have_count(0)
            await expect(start).to_be_visible()
            self.assertIsNone(ws.screen)
            self.assertEqual(await page.evaluate("testTrack.readyState"), "ended")
            self.assertEqual(ws.access.session_id, settings["session_id"])
            await page.evaluate("window.surface = 'browser'")
            await start.click()
            await expect(stop).to_be_visible()
            await page.evaluate("testTrack.dispatchEvent(new Event('ended'))")
            await expect(start).to_be_visible()
            self.assertIsNone(ws.screen)
            await start.click()
            await expect(stop).to_be_visible()
            # A real reload ends the old track and never reopens the picker silently.
            await page.reload()
            await self.expand_workspace(page)
            await expect(start).to_be_visible()
            self.assertIsNone(ws.screen)
            self.assertEqual(await page.evaluate("window.picks"), 0)
            await start.click()
            await expect(stop).to_be_visible()
            await self.api("full-stop", session_id=settings["session_id"])
            await wait_for("testTrack.readyState === 'ended'")
            await expect(stop).not_to_be_visible()
            self.assertIsNone(ws.screen)
            self.assertFalse(errors)
            await browser.close()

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
            await self.expand_workspace(page)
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
            await expect(page.locator(".workspace-detail")).to_contain_text("当前连接可直接执行已开放的文件修改")
            self.assertNotIn(issued["value"], await page.content())
            self.assertEqual((await self.call_at(url, "request_shell", command="Write-Output 123"))["output"].strip(), "123")
            await profiles.get_by_role("button", name="要求审核").click()
            await expect(page.locator("#access-alert")).to_be_hidden()
            await expect(behavior).to_contain_text("文件修改需逐条审批")
            await expect(page.locator(".workspace-detail")).not_to_contain_text("当前连接可直接执行已开放的文件修改")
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
            await self.expand_workspace(page)
            full = page.locator("#ws-profiles .mode-button[data-mode=full]")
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
                await self.expand_workspace(page)
                full = page.locator(".mode-button[data-mode=full]")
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
            await self.expand_workspace(page)
            full = page.locator(".mode-button[data-mode=full]")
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
            await self.expand_workspace(page)
            full = page.locator(".mode-button[data-mode=full]")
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
            await self.expand_workspace(page)
            await expect(page.locator("#access-alert")).to_contain_text("仅本机")
            await expect(page.locator(".mode-button[data-mode=full]")).to_have_attribute("aria-pressed", "false")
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
