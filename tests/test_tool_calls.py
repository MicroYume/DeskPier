"""Ordinary MCP call history lifecycle and privacy, without a real process or listener."""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from mcp import types

from gateway.config import Store, UserError
from gateway.runtime import Hub, caller


FIELDS = {
    "id",
    "name",
    "started",
    "source",
    "status",
    "duration_ms",
    "argument_count",
    "argument_names",
    "result_count",
    "structured",
}
STATUSES = {"running", "completed", "error", "interrupted", "cancelled", "revoked"}


class FakeSession:
    def __init__(self):
        self.calls = []
        self.handler = None

    async def call_tool(self, name, arguments, read_timeout_seconds):
        self.calls.append((name, arguments, read_timeout_seconds))
        if self.handler is None:
            raise AssertionError("fake session has no handler")
        return await self.handler(name, arguments)


class ToolCallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="tool-calls-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = Store(root / "servers.json", root / "config.toml")
        self.store.settings.servers["demo"].enabled = False
        self.hub = Hub(self.store)
        self.backend = self.hub.backends["demo"]
        self.backend.state = "running"
        self.backend.tools = {
            "alpha": types.Tool(
                name="alpha",
                description="synthetic ordinary MCP tool",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "mode": {"type": "string"},
                    },
                },
            )
        }
        self.backend.spec.allowed_tools = ["alpha"]
        self.session = FakeSession()
        self.backend.session = self.session

    async def call(self, name="alpha", arguments=None):
        token = caller.set((False, self.backend.local_token))
        try:
            return await self.backend.call(name, {} if arguments is None else arguments)
        finally:
            caller.reset(token)

    async def listing(self):
        data = await self.backend.action("call-list", {"id": "demo"})
        self.assertEqual(set(data), {"revision", "rows"})
        self.assertIs(type(data["revision"]), int)
        self.assertGreaterEqual(data["revision"], 0)
        self.assertIsInstance(data["rows"], list)
        for row in data["rows"]:
            self.assert_row(row)
        return data

    def assert_row(self, row):
        self.assertEqual(set(row), FIELDS)
        self.assertIsInstance(row["id"], str)
        self.assertTrue(row["id"])
        self.assertIsInstance(row["name"], str)
        self.assertIn(type(row["started"]), (int, float))
        self.assertEqual(row["source"], "local")
        self.assertIn(row["status"], STATUSES)
        self.assertTrue(row["duration_ms"] is None or type(row["duration_ms"]) in (int, float))
        if row["duration_ms"] is not None:
            self.assertGreaterEqual(row["duration_ms"], 0)
        self.assertIs(type(row["argument_count"]), int)
        self.assertGreaterEqual(row["argument_count"], 0)
        self.assertIsInstance(row["argument_names"], list)
        self.assertTrue(all(isinstance(name, str) for name in row["argument_names"]))
        self.assertEqual(len(row["argument_names"]), len(set(row["argument_names"])))
        self.assertTrue(row["result_count"] is None or type(row["result_count"]) is int)
        if row["result_count"] is not None:
            self.assertGreaterEqual(row["result_count"], 0)
        self.assertIs(type(row["structured"]), bool)

    def assert_matches_info(self, data, count):
        info = self.backend.info()
        self.assertEqual(info["call_count"], count)
        self.assertEqual(info["call_revision"], data["revision"])

    def assert_private_text_absent(self, data, *values):
        exposed = json.dumps([self.backend.info(), data], ensure_ascii=False)
        for value in values:
            self.assertNotIn(value, exposed)

    def track(self, task, release=None):
        async def cleanup():
            if release is not None:
                release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)

    async def test_unauthorized_call_is_not_recorded(self):
        initial = await self.listing()
        self.assertEqual(initial["rows"], [])
        self.assert_matches_info(initial, 0)
        self.backend.spec.allowed_tools = []
        result = await self.call(arguments={"text": "PRIVATE_NOT_FORWARDED"})
        self.assertTrue(result.isError)
        self.assertEqual(self.session.calls, [])
        current = await self.listing()
        self.assertEqual(current, initial)
        self.assert_matches_info(current, 0)
        self.assert_private_text_absent(current, "PRIVATE_NOT_FORWARDED")

    async def test_success_and_tool_error_expose_only_safe_metadata(self):
        async def handler(name, arguments):
            if arguments["mode"] == "error":
                return types.CallToolResult(
                    isError=True,
                    content=[types.TextContent(type="text", text="PRIVATE_TOOL_ERROR")],
                )
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="PRIVATE_OUTPUT"),
                    types.TextContent(type="text", text="second synthetic block"),
                ],
                structuredContent={"private": "PRIVATE_STRUCTURED"},
            )

        self.session.handler = handler
        before = time.time()
        success = await self.call(arguments={
            "text": "PRIVATE_ARGUMENT_VALUE",
            "mode": "success",
            "PRIVATE_UNKNOWN_KEY": "PRIVATE_UNKNOWN_VALUE",
        })
        self.assertFalse(success.isError)
        failure = await self.call(arguments={"text": "PRIVATE_ERROR_ARGUMENT", "mode": "error"})
        self.assertTrue(failure.isError)
        after = time.time()
        data = await self.listing()
        self.assert_matches_info(data, 2)
        self.assertEqual(len(data["rows"]), 2)
        error_row, success_row = data["rows"]
        self.assertNotEqual(error_row["id"], success_row["id"])
        self.assertEqual(success_row["status"], "completed")
        self.assertEqual(success_row["name"], "alpha")
        self.assertEqual(success_row["argument_count"], 3)
        self.assertEqual(set(success_row["argument_names"]), {"text", "mode"})
        self.assertNotIn("PRIVATE_UNKNOWN_KEY", success_row["argument_names"])
        self.assertEqual(success_row["result_count"], 2)
        self.assertTrue(success_row["structured"])
        self.assertIsNotNone(success_row["duration_ms"])
        self.assertEqual(error_row["status"], "error")
        self.assertEqual(error_row["argument_count"], 2)
        self.assertEqual(set(error_row["argument_names"]), {"text", "mode"})
        self.assertEqual(error_row["result_count"], 1)
        self.assertFalse(error_row["structured"])
        self.assertIsNotNone(error_row["duration_ms"])
        for row in data["rows"]:
            self.assertGreaterEqual(row["started"], before)
            self.assertLessEqual(row["started"], after)
        self.assert_private_text_absent(
            data,
            "PRIVATE_ARGUMENT_VALUE",
            "PRIVATE_UNKNOWN_KEY",
            "PRIVATE_UNKNOWN_VALUE",
            "PRIVATE_OUTPUT",
            "PRIVATE_STRUCTURED",
            "PRIVATE_ERROR_ARGUMENT",
            "PRIVATE_TOOL_ERROR",
        )

    async def test_exception_and_cancellation_have_distinct_terminal_states(self):
        started = asyncio.Event()
        waiting = asyncio.Event()

        async def handler(name, arguments):
            if arguments["mode"] == "exception":
                raise RuntimeError("PRIVATE_BACKEND_EXCEPTION")
            started.set()
            await waiting.wait()
            raise AssertionError("cancelled fake call resumed")

        self.session.handler = handler
        result = await self.call(arguments={"mode": "exception"})
        self.assertTrue(result.isError)
        self.assertNotIn("PRIVATE_BACKEND_EXCEPTION", str(result.content))
        interrupted = await self.listing()
        self.assert_matches_info(interrupted, 1)
        self.assertEqual(interrupted["rows"][0]["status"], "interrupted")
        self.assertIsNone(interrupted["rows"][0]["result_count"])
        self.assertFalse(interrupted["rows"][0]["structured"])
        self.assertIsNotNone(interrupted["rows"][0]["duration_ms"])
        self.assert_private_text_absent(interrupted, "PRIVATE_BACKEND_EXCEPTION")

        task = asyncio.create_task(self.call(arguments={"mode": "wait", "text": "PRIVATE_CANCEL_ARGUMENT"}))
        self.track(task, waiting)
        await asyncio.wait_for(started.wait(), 1)
        running = await self.listing()
        self.assert_matches_info(running, 2)
        self.assertEqual(running["rows"][0]["status"], "running")
        self.assertIsNone(running["rows"][0]["duration_ms"])
        self.assertIsNone(running["rows"][0]["result_count"])
        self.assertFalse(running["rows"][0]["structured"])
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        cancelled = await self.listing()
        self.assert_matches_info(cancelled, 2)
        self.assertEqual(cancelled["rows"][0]["status"], "cancelled")
        self.assertIsNone(cancelled["rows"][0]["result_count"])
        self.assertIsNotNone(cancelled["rows"][0]["duration_ms"])
        self.assert_private_text_absent(cancelled, "PRIVATE_BACKEND_EXCEPTION", "PRIVATE_CANCEL_ARGUMENT")

    async def test_revocation_during_forwarded_call_is_terminal_revoked(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(name, arguments):
            started.set()
            await release.wait()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="PRIVATE_REVOKED_OUTPUT")]
            )

        self.session.handler = handler
        task = asyncio.create_task(self.call(arguments={"text": "PRIVATE_REVOKE_ARGUMENT"}))
        self.track(task, release)
        await asyncio.wait_for(started.wait(), 1)
        running = await self.listing()
        self.assertEqual(running["rows"][0]["status"], "running")
        self.backend.permissions([])
        release.set()
        result = await task
        self.assertTrue(result.isError)
        self.assertIn("撤销", result.content[0].text)
        data = await self.listing()
        self.assert_matches_info(data, 1)
        self.assertEqual(data["rows"][0]["status"], "revoked")
        self.assertIsNotNone(data["rows"][0]["duration_ms"])
        self.assert_private_text_absent(data, "PRIVATE_REVOKE_ARGUMENT", "PRIVATE_REVOKED_OUTPUT")

    async def test_clear_running_ignores_late_finish_and_checks_revision(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(name, arguments):
            started.set()
            await release.wait()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="PRIVATE_LATE_OUTPUT")]
            )

        self.session.handler = handler
        task = asyncio.create_task(self.call(arguments={"text": "PRIVATE_RUNNING_ARGUMENT"}))
        self.track(task, release)
        await asyncio.wait_for(started.wait(), 1)
        running = await self.listing()
        old_revision = running["revision"]
        await self.backend.action("call-clear", {"id": "demo", "revision": old_revision})
        cleared = await self.listing()
        self.assertEqual(cleared["rows"], [])
        self.assertGreater(cleared["revision"], old_revision)
        self.assert_matches_info(cleared, 0)
        release.set()
        result = await task
        self.assertFalse(result.isError)
        late = await self.listing()
        self.assertEqual(late, cleared)
        self.assert_matches_info(late, 0)
        with self.assertRaises(UserError):
            await self.backend.action("call-clear", {"id": "demo", "revision": old_revision})
        for invalid in (None, True, 1.5, str(cleared["revision"]), [], {}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(UserError):
                    await self.backend.action("call-clear", {"id": "demo", "revision": invalid})
        self.assertEqual(await self.listing(), cleared)
        self.assert_private_text_absent(late, "PRIVATE_RUNNING_ARGUMENT", "PRIVATE_LATE_OUTPUT")

    async def test_parameter_limits_optional_arguments_and_independent_snapshots(self):
        async def handler(name, arguments):
            return types.CallToolResult(content=[])

        self.session.handler = handler
        schema = self.backend.tools["alpha"].inputSchema
        fields = [f"field_{i}" for i in range(18)]
        keys = ["", "too_long" * 11, "bad\nkey", *fields]
        schema["properties"] = {key: {} for key in keys}
        await self.call(arguments=dict.fromkeys(keys, "PRIVATE_VALUE"))
        row = (await self.listing())["rows"][0]
        self.assertEqual(row["argument_count"], len(keys))
        self.assertEqual(row["argument_names"], fields[:16])
        row["argument_names"].append("mutated")
        self.assertEqual((await self.listing())["rows"][0]["argument_names"], fields[:16])
        schema["properties"] = None
        await self.call(arguments={"PRIVATE_UNKNOWN_KEY": 1})
        token = caller.set((False, self.backend.local_token))
        try:
            await self.backend.call("alpha", None)
        finally:
            caller.reset(token)
        data = await self.listing()
        self.assertEqual([r["argument_names"] for r in data["rows"][:2]], [[], []])
        self.assertEqual(data["rows"][0]["argument_count"], 0)
        self.assert_private_text_absent(data, "PRIVATE_UNKNOWN_KEY", "PRIVATE_VALUE")

    async def test_latest_thirty_total_count_eviction_and_versions(self):
        names = [f"tool-{index:02d}" for index in range(31)]
        self.backend.tools = {
            name: types.Tool(name=name, inputSchema={"type": "object", "properties": {}})
            for name in names
        }
        self.backend.spec.allowed_tools = names.copy()

        async def handler(name, arguments):
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"PRIVATE_OUTPUT_{name}")]
            )

        self.session.handler = handler
        previous_revision = (await self.listing())["revision"]
        for index, name in enumerate(names, 1):
            result = await self.call(name=name)
            self.assertFalse(result.isError)
            info = self.backend.info()
            self.assertEqual(info["call_count"], index)
            self.assertGreater(info["call_revision"], previous_revision)
            previous_revision = info["call_revision"]
        data = await self.listing()
        self.assert_matches_info(data, 31)
        self.assertEqual(len(data["rows"]), 30)
        self.assertEqual([row["name"] for row in data["rows"]], names[:0:-1])
        self.assertEqual(len({row["id"] for row in data["rows"]}), 30)
        with self.assertRaises(UserError):
            await self.backend.action("call-clear", {"id": "demo", "revision": data["revision"] - 1})
        self.assertEqual(await self.listing(), data)
        await self.backend.action("call-clear", {"id": "demo", "revision": data["revision"]})
        cleared = await self.listing()
        self.assertEqual(cleared["rows"], [])
        self.assertGreater(cleared["revision"], data["revision"])
        self.assert_matches_info(cleared, 0)


if __name__ == "__main__":
    unittest.main()
