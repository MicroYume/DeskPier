"""Recursive discovery through a real temporary Tree; never reads installed workspace data."""

import os
import tempfile
import unittest
from pathlib import Path

from gateway.config import UserError
from gateway.workspace.discovery import find_files
from gateway.workspace.storage import Tree


def temp(case):
    folder = tempfile.TemporaryDirectory(prefix="gateway-discovery-")
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


@unittest.skipUnless(os.name == "nt", "Windows workspace discovery")
class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = temp(self)

    def test_all_file_directory_and_literal_query(self):
        (self.root / "docs" / "nested").mkdir(parents=True)
        (self.root / "docs" / "ReadMe.TXT").write_text("readme", "utf8")
        (self.root / "docs" / "nested" / "literal[1].txt").write_text("sample", "utf8")
        (self.root / "other.txt").write_text("other", "utf8")
        with Tree(str(self.root)) as tree:
            found = find_files(tree, {})
            self.assertEqual(
                [item["path"] for item in found["items"]],
                ["docs", "docs/nested", "docs/nested/literal[1].txt", "docs/ReadMe.TXT", "other.txt"],
            )
            self.assertEqual(found["scanned"], 5)
            self.assertFalse(found["truncated"])
            self.assertTrue(all(set(item) == {"path", "type", "bytes"} for item in found["items"]))
            self.assertNotIn(str(self.root), str(found))
            self.assertEqual(
                [item["path"] for item in find_files(tree, {"kind": "directory"})["items"]],
                ["docs", "docs/nested"],
            )
            self.assertEqual(
                [item["path"] for item in find_files(tree, {"path": "docs", "kind": "file"})["items"]],
                ["docs/nested/literal[1].txt", "docs/ReadMe.TXT"],
            )
            self.assertEqual(
                [item["path"] for item in find_files(tree, {"query": "README"})["items"]],
                ["docs/ReadMe.TXT"],
            )
            self.assertEqual(
                [item["path"] for item in find_files(tree, {"query": "[1]"})["items"]],
                ["docs/nested/literal[1].txt"],
            )
            self.assertEqual(find_files(tree, {"query": "*.txt"})["items"], [])

    def test_project_markers_include_project_root(self):
        (self.root / "apps" / "web").mkdir(parents=True)
        (self.root / "solution").mkdir()
        (self.root / "pyproject.toml").write_text("[project]\n", "utf8")
        (self.root / "apps" / "web" / "package.json").write_text("{}\n", "utf8")
        (self.root / "apps" / "web" / "notes.txt").write_text("not a marker", "utf8")
        (self.root / "Cargo.toml").write_text("[package]\n", "utf8")
        (self.root / "solution" / "Demo.csproj").write_text("<Project />\n", "utf8")
        with Tree(str(self.root)) as tree:
            found = find_files(tree, {"kind": "project"})
            self.assertEqual(
                [item["path"] for item in found["items"]],
                ["apps/web/package.json", "Cargo.toml", "pyproject.toml", "solution/Demo.csproj"],
            )
            self.assertEqual(
                [item["project_root"] for item in found["items"]],
                ["apps/web", ".", ".", "solution"],
            )
            self.assertTrue(
                all(set(item) == {"path", "type", "bytes", "project_root"} for item in found["items"])
            )
            self.assertTrue(all(item["type"] == "file" for item in found["items"]))
            self.assertFalse(found["truncated"])
            self.assertEqual(found["scanned"], 8)

    def test_logs_are_newest_first_and_support_live_append(self):
        logs = self.root / "logs"
        logs.mkdir()
        old = logs / "app.log"
        rotated = logs / "app.log.1"
        newest = self.root / "current.LOG"
        ignored = self.root / "app.log.txt"
        for path, text in ((old, "old"), (rotated, "rotated"), (newest, "newest"), (ignored, "ignored")):
            path.write_text(text, "utf8")
        base = 1_700_000_000
        os.utime(old, (base, base))
        os.utime(rotated, (base + 10, base + 10))
        os.utime(newest, (base + 20, base + 20))
        live = self.root / "live.log"
        with Tree(str(self.root)) as tree:
            found = find_files(tree, {"kind": "log"})
            self.assertEqual(
                [item["path"] for item in found["items"]],
                ["current.LOG", "logs/app.log.1", "logs/app.log"],
            )
            self.assertTrue(
                all(set(item) == {"path", "type", "bytes", "modified"} for item in found["items"])
            )
            for item in found["items"]:
                self.assertEqual(item["type"], "file")
                self.assertIsInstance(item["modified"], float)
                self.assertAlmostEqual(item["modified"], (self.root / item["path"]).stat().st_mtime, places=3)
            with live.open("a", encoding="utf8", newline="\n") as active:
                active.write("first\n")
                active.flush()
                first = find_files(tree, {"kind": "log", "query": "live.log"})
                self.assertEqual([item["path"] for item in first["items"]], ["live.log"])
                self.assertEqual(first["items"][0]["bytes"], 6)
                active.write("second\n")
                active.flush()
                second = find_files(tree, {"kind": "log", "query": "live.log"})
                self.assertEqual(second["items"][0]["bytes"], 13)
                self.assertNotIn("first", str(second))
                self.assertNotIn("second", str(second))

    def test_output_limit_and_argument_contract(self):
        for index in range(45):
            (self.root / f"file-{index:02}.txt").touch()
        with Tree(str(self.root)) as tree:
            default = find_files(tree, {})
            self.assertEqual(len(default["items"]), 40)
            self.assertEqual(default["scanned"], 45)
            self.assertTrue(default["truncated"])
            self.assertEqual(len(find_files(tree, {"limit": 1})["items"]), 1)
            complete = find_files(tree, {"limit": 100, "query": ""})
            self.assertEqual(len(complete["items"]), 45)
            self.assertFalse(complete["truncated"])
            exact = find_files(tree, {"limit": 45})
            self.assertEqual(len(exact["items"]), 45)
            self.assertFalse(exact["truncated"])
            invalid = [
                None,
                [],
                {"unknown": 1},
                {"path": 1},
                {"query": None},
                {"query": "x" * 129},
                {"kind": "glob"},
                {"kind": []},
                {"limit": 0},
                {"limit": 101},
                {"limit": True},
                {"limit": 1.0},
            ]
            for args in invalid:
                with self.subTest(args=args), self.assertRaises(UserError):
                    find_files(tree, args)
            with self.assertRaises(UserError):
                find_files(tree, {"path": "file-00.txt"})

    def test_ignore_hidden_reparse_points_and_hardlinks(self):
        import _winapi
        import win32api
        import win32con

        external = temp(self)
        (external / "outside.log").write_text("private", "utf8")
        _winapi.CreateJunction(str(external), str(self.root / "junction"))
        (self.root / "hard.log").hardlink_to(external / "outside.log")
        (self.root / "ignored").mkdir()
        (self.root / "ignored" / "secret.log").write_text("ignored", "utf8")
        (self.root / "skip.tmp").write_text("ignored", "utf8")
        (self.root / ".env.example").write_text("ignored", "utf8")
        (self.root / "hidden.log").write_text("hidden", "utf8")
        win32api.SetFileAttributes(str(self.root / "hidden.log"), win32con.FILE_ATTRIBUTE_HIDDEN)
        (self.root / "visible.txt").write_text("visible", "utf8")
        (self.root / ".mcpignore").write_text("ignored/\n*.tmp\n", "utf8")
        with Tree(str(self.root)) as tree:
            found = find_files(tree, {"limit": 100})
            self.assertEqual([item["path"] for item in found["items"]], ["visible.txt"])
            self.assertEqual(found["scanned"], 8)
            self.assertEqual(find_files(tree, {"kind": "log"})["items"], [])
            self.assertNotIn(str(external), str(found))
            self.assertNotIn("private", str(found))

    def test_scan_limit_marks_partial_results(self):
        for index in range(2001):
            (self.root / f"file-{index:04}.txt").touch()
        with Tree(str(self.root)) as tree:
            found = find_files(tree, {"limit": 100})
            self.assertEqual(found["scanned"], 2000)
            self.assertEqual(len(found["items"]), 100)
            self.assertTrue(found["truncated"])


if __name__ == "__main__":
    unittest.main()
