"""Pure-memory command history behavior with synthetic commands and outcomes."""

import unittest
from unittest.mock import patch

from gateway.config import UserError
from gateway.workspace.command_log import CommandLog


FIELDS = {
    "id", "preview", "source", "mode", "share_output", "started",
    "status", "exit_code", "duration_ms",
}


class CommandLogTests(unittest.TestCase):
    def setUp(self):
        self.log = CommandLog()

    def begin(self, key="request-1", command="Write-Output 'sample'", **overrides):
        values = {
            "source": "link", "mode": "ask", "share_output": True, "started": 1_700_000_000,
        }
        values.update(overrides)
        self.log.begin(key, command, **values)

    def test_empty_and_begin_expose_latest_fixed_rows(self):
        self.assertEqual(len(self.log), 0)
        self.assertEqual(self.log.rows(), [])
        self.assertEqual(self.log.revision, 0)
        self.begin("first")
        self.assertEqual(self.log.rows(), [{
            "id": "first",
            "preview": "Write-Output 'sample'",
            "source": "link",
            "mode": "ask",
            "share_output": True,
            "started": 1_700_000_000,
            "status": "running",
            "exit_code": None,
            "duration_ms": None,
        }])
        self.begin(
            "second", "Get-Date", source="oauth", mode="auto",
            share_output=False, started=1_700_000_100,
        )
        self.begin("third", "Get-Location", source="local", mode="full")
        self.assertEqual(len(self.log), 3)
        self.assertEqual(self.log.revision, 3)
        self.assertEqual([row["id"] for row in self.log.rows()], ["third", "second", "first"])
        self.assertTrue(all(set(row) == FIELDS for row in self.log.rows()))
        self.assertEqual(self.log.detail("second"), {
            **self.log.rows()[1], "command": "Get-Date",
        })

    def test_preview_is_single_line_and_truncates_with_an_indicator(self):
        command = "Write-Output 'first'\r\n" + "x" * 150 + "\nnext\u2028last"
        self.begin("long", command)
        row = self.log.rows()[0]
        self.assertEqual(len(row["preview"]), 110)
        self.assertTrue(row["preview"].startswith("Write-Output 'first' "))
        self.assertTrue(row["preview"].endswith("…"))
        self.assertFalse(set(row["preview"]).intersection("\r\n\u2028\u2029"))
        self.assertEqual(self.log.detail("long")["command"], command)
        self.begin("exact", "a" * 110)
        self.assertEqual(self.log.detail("exact")["preview"], "a" * 110)

    def test_finish_uses_monotonic_and_copies_only_status_and_integer_exit_code(self):
        outcome = {
            "status": "completed", "exit_code": 0,
            "output": "SYNTHETIC_PRIVATE_OUTPUT", "truncated": False,
        }
        with patch("gateway.workspace.command_log.monotonic", side_effect=[50.0, 50.1254]):
            self.begin()
            self.log.finish("request-1", outcome)
        row = self.log.rows()[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["duration_ms"], 125)
        self.assertEqual(set(row), FIELDS)
        self.assertNotIn("output", row)
        self.assertNotIn("truncated", row)
        self.assertEqual(self.log.revision, 2)
        outcome.update(status="failed", exit_code=9, output="changed")
        self.assertEqual(self.log.rows()[0]["status"], "completed")
        self.assertEqual(self.log.rows()[0]["exit_code"], 0)
        self.assertNotIn("SYNTHETIC_PRIVATE_OUTPUT", str(self.log.rows()))

    def test_non_integer_exit_code_is_omitted_and_unknown_finish_is_quiet(self):
        with patch("gateway.workspace.command_log.monotonic", side_effect=[10.0, 10.001]):
            self.begin()
            self.log.finish("request-1", {"status": "cancelled", "exit_code": True})
        self.assertEqual(self.log.rows()[0]["status"], "cancelled")
        self.assertIsNone(self.log.rows()[0]["exit_code"])
        revision = self.log.revision
        with patch("gateway.workspace.command_log.monotonic", side_effect=AssertionError("unused clock")):
            self.log.finish("missing", {"status": "completed", "exit_code": 0})
        self.assertEqual(self.log.revision, revision)
        self.assertEqual(len(self.log), 1)

    def test_clear_invalidates_detail_and_ignores_late_finish(self):
        self.begin()
        with self.assertRaises(UserError) as unknown:
            self.log.detail("unknown")
        self.log.clear()
        self.assertEqual(len(self.log), 0)
        self.assertEqual(self.log.rows(), [])
        self.assertEqual(self.log.revision, 2)
        with self.assertRaises(UserError) as cleared:
            self.log.detail("request-1")
        self.assertEqual(str(cleared.exception), str(unknown.exception))
        self.log.finish("request-1", {"status": "completed", "exit_code": 0})
        self.assertEqual(self.log.revision, 2)
        self.log.clear()
        self.assertEqual(self.log.revision, 2)

    def test_returned_rows_and_detail_cannot_modify_internal_records(self):
        self.begin()
        rows = self.log.rows()
        rows[0]["status"] = "changed"
        rows[0]["preview"] = "changed"
        rows.append({"id": "injected"})
        detail = self.log.detail("request-1")
        detail["command"] = "changed"
        detail["source"] = "changed"
        current = self.log.rows()
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["status"], "running")
        self.assertEqual(current[0]["preview"], "Write-Output 'sample'")
        self.assertEqual(self.log.detail("request-1")["command"], "Write-Output 'sample'")
        self.assertEqual(self.log.detail("request-1")["source"], "link")
        self.assertEqual(self.log.revision, 1)

    def test_rows_show_latest_thirty_while_len_counts_all_records(self):
        for index in range(35):
            self.begin(f"request-{index}", f"Write-Output {index}")
        rows = self.log.rows()
        self.assertEqual(len(self.log), 35)
        self.assertEqual(len(rows), 30)
        self.assertEqual([row["id"] for row in rows], [f"request-{i}" for i in range(34, 4, -1)])
        for key in ("request-0", "request-4", []):
            with self.assertRaises(UserError):
                self.log.detail(key)
        self.assertEqual(self.log.detail("request-5")["command"], "Write-Output 5")
        self.log.finish("request-0", {"status": "completed"})
        self.assertEqual(self.log.revision, 35)


if __name__ == "__main__":
    unittest.main()
