"""Real-file behavior tests for isolated in-memory workspace drafts."""

import sys
import tempfile
import unittest
from pathlib import Path

from gateway.config import UserError
from gateway.workspace import inspect_folder
from gateway.workspace.draft import Draft, MAX_BYTES, MAX_FILES
from gateway.workspace.storage import LIMIT


def temporary(case):
    folder = tempfile.TemporaryDirectory(prefix="gateway-draft-")
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


@unittest.skipUnless(sys.platform == "win32", "Windows workspace")
class DraftTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary(self)
        self.original = b"hello\r\n"
        (self.root / "note.txt").write_bytes(self.original)
        (self.root / "untouched.txt").write_text("read me", "utf-8")
        self.draft = Draft(inspect_folder(str(self.root)))

    def assert_disk_original(self):
        self.assertEqual((self.root / "note.txt").read_bytes(), self.original)

    def assert_conflict(self, operation, *args):
        with self.assertRaisesRegex(UserError, "冲突"):
            getattr(self.draft, operation)(*args)

    def test_continuous_edit_create_read_and_disk_immutability(self):
        self.draft.edit_text("note.txt", "hello", "phase1")
        self.assertEqual(self.draft.read_text("note.txt"), "phase1\r\n")
        self.assert_disk_original()
        self.draft.edit_text("note.txt", "phase1", "phase2")
        self.assertEqual(self.draft.read_text("note.txt"), "phase2\r\n")
        self.assert_disk_original()

        (self.root / "sub").mkdir()
        self.draft.write_text("sub/new.txt", "first\r\n")
        self.assertEqual(self.draft.read_text("sub/new.txt"), "first\r\n")
        self.draft.edit_text("sub/new.txt", "first", "second")
        self.assertEqual(self.draft.read_text("sub/new.txt"), "second\r\n")
        self.assertFalse((self.root / "sub/new.txt").exists())
        self.assertEqual(self.draft.read_text("untouched.txt"), "read me")
        with self.assertRaises(UserError):
            self.draft.write_text("missing/new.txt", "no parent")

    def test_merge_revert_independent_changes_discard_and_two_drafts(self):
        self.draft.edit_text("note.txt", "hello", "phase1")
        self.draft.edit_text("note.txt", "phase1", "phase2")
        self.assertEqual(
            self.draft.changes(),
            {"note.txt": {"before": "hello\r\n", "after": "phase2\r\n"}},
        )
        exported = self.draft.changes()
        exported["note.txt"]["before"] = "corrupt"
        exported["note.txt"]["after"] = "corrupt"
        exported["other.txt"] = {"before": None, "after": "other"}
        self.assertEqual(
            self.draft.changes(),
            {"note.txt": {"before": "hello\r\n", "after": "phase2\r\n"}},
        )
        self.draft.edit_text("note.txt", "phase2", "hello")
        self.assertEqual(self.draft.changes(), {})
        self.assertEqual(self.draft.read_text("note.txt"), "hello\r\n")

        other = Draft(inspect_folder(str(self.root)))
        self.draft.write_text("note.txt", "mine")
        self.assertEqual(other.read_text("note.txt"), "hello\r\n")
        self.assertEqual(other.changes(), {})
        other.write_text("note.txt", "other")
        self.assertEqual(self.draft.read_text("note.txt"), "mine")
        self.assertEqual(other.read_text("note.txt"), "other")
        self.assert_disk_original()
        self.draft.discard()
        for operation, args in (
            ("read_text", ("note.txt",)),
            ("write_text", ("note.txt", "no")),
            ("edit_text", ("note.txt", "hello", "no")),
            ("changes", ()),
        ):
            with self.subTest(operation=operation), self.assertRaises(UserError):
                getattr(self.draft, operation)(*args)
        self.assertEqual(other.read_text("note.txt"), "other")
        self.assert_disk_original()
        self.draft.discard()

    def test_tree_rules_aliases_unique_matches_and_empty_text(self):
        folder = self.root / "Folder"
        folder.mkdir()
        (folder / "Readme.TXT").write_text("hello", "utf-8")
        self.draft.edit_text("Folder\\Readme.TXT", "hello", "first")
        self.assertEqual(self.draft.read_text("folder/readme.txt"), "first")
        self.draft.write_text("FOLDER\\README.txt", "second")
        self.assertEqual(self.draft.read_text("Folder/Readme.TXT"), "second")
        self.assertEqual(list(self.draft.changes()), ["Folder/Readme.TXT"])
        self.assertEqual((folder / "Readme.TXT").read_text("utf-8"), "hello")

        (self.root / "many.txt").write_text("same same", "utf-8")
        with self.assertRaisesRegex(UserError, "一次"):
            self.draft.edit_text("many.txt", "same", "different")
        self.assertEqual(self.draft.read_text("many.txt"), "same same")
        self.draft.edit_text("many.txt", "same same", "")
        self.assertEqual(self.draft.read_text("many.txt"), "")
        self.draft.write_text("empty.txt", "")
        self.assertEqual(self.draft.read_text("empty.txt"), "")
        self.assertFalse((self.root / "empty.txt").exists())

        (self.root / "ignored.txt").write_text("secret", "utf-8")
        (self.root / ".mcpignore").write_text("ignored.txt\n", "utf-8")
        with self.assertRaises(UserError):
            self.draft.read_text("ignored.txt")
        with self.assertRaises(UserError):
            self.draft.write_text("ignored.txt", "not allowed")
        import win32api
        import win32con

        (self.root / "hidden.txt").write_text("secret", "utf-8")
        win32api.SetFileAttributes(
            str(self.root / "hidden.txt"), win32con.FILE_ATTRIBUTE_HIDDEN
        )
        with self.assertRaises(UserError):
            self.draft.write_text("hidden.txt", "not allowed")

    def test_external_modification_delete_and_identity_conflicts_keep_baseline(self):
        self.draft.edit_text("note.txt", "hello", "draft")
        (self.root / "note.txt").write_text("outside", "utf-8")
        for operation, args in (
            ("read_text", ("note.txt",)),
            ("write_text", ("note.txt", "no")),
            ("edit_text", ("note.txt", "draft", "no")),
            ("changes", ()),
        ):
            self.assert_conflict(operation, *args)
            self.assertEqual((self.root / "note.txt").read_text("utf-8"), "outside")
        (self.root / "note.txt").write_bytes(self.original)
        self.assertEqual(self.draft.read_text("note.txt"), "draft\r\n")

        (self.root / "note.txt").unlink()
        self.assert_conflict("read_text", "note.txt")
        self.assert_conflict("changes")
        (self.root / "note.txt").write_bytes(self.original)
        self.assertEqual(self.draft.read_text("note.txt"), "draft\r\n")

        identity_parent = temporary(self)
        project = identity_parent / "project"
        self.root.rename(project)
        self.root = project
        self.draft = Draft(inspect_folder(str(project)))
        moved = identity_parent / "original"
        project.rename(moved)
        project.mkdir()
        self.root = project
        (self.root / "note.txt").write_bytes(self.original)
        self.assertTrue(moved.is_dir() and project.is_dir())
        self.assertNotEqual(
            inspect_folder(str(moved)).identity,
            inspect_folder(str(project)).identity,
        )
        for operation, args in (
            ("read_text", ("note.txt",)),
            ("write_text", ("note.txt", "no")),
            ("edit_text", ("note.txt", "hello", "no")),
            ("changes", ()),
        ):
            with self.subTest(identity=operation), self.assertRaisesRegex(
                UserError, "工作区目录已更换"
            ):
                getattr(self.draft, operation)(*args)
        self.assertEqual((moved / "note.txt").read_bytes(), self.original)

    def test_case_mapping_does_not_merge_distinct_existing_files(self):
        sharp = self.root / "Straße.txt"
        expanded = self.root / "Strasse.txt"
        sharp.write_text("same", "utf-8")
        expanded.write_text("same", "utf-8")
        self.assertFalse(sharp.samefile(expanded))

        self.draft.write_text("Straße.txt", "one")
        self.assertEqual(self.draft.read_text("Strasse.txt"), "same")
        self.draft.write_text("Strasse.txt", "two")
        self.assertEqual(self.draft.read_text("Straße.txt"), "one")
        self.assertEqual(self.draft.read_text("Strasse.txt"), "two")
        self.assertEqual(
            self.draft.changes(),
            {
                "Straße.txt": {"before": "same", "after": "one"},
                "Strasse.txt": {"before": "same", "after": "two"},
            },
        )
        self.draft.write_text("Straße.txt", "same")
        self.assertEqual(self.draft.read_text("Strasse.txt"), "two")
        self.assertEqual(
            self.draft.changes(),
            {"Strasse.txt": {"before": "same", "after": "two"}},
        )
        self.assertEqual(sharp.read_text("utf-8"), "same")
        self.assertEqual(expanded.read_text("utf-8"), "same")

    def test_case_mapping_does_not_merge_distinct_new_files(self):
        self.draft.write_text("Straße.txt", "one")
        self.assertFalse((self.root / "Straße.txt").exists())
        self.assertFalse((self.root / "Strasse.txt").exists())
        with self.assertRaises(UserError):
            self.draft.read_text("Strasse.txt")
        self.draft.write_text("Strasse.txt", "two")
        self.assertEqual(self.draft.read_text("Straße.txt"), "one")
        self.assertEqual(self.draft.read_text("Strasse.txt"), "two")
        self.assertEqual(
            self.draft.changes(),
            {
                "Straße.txt": {"before": None, "after": "one"},
                "Strasse.txt": {"before": None, "after": "two"},
            },
        )
        self.assertFalse((self.root / "Straße.txt").exists())
        self.assertFalse((self.root / "Strasse.txt").exists())

    def test_edit_rejects_no_change_relative_to_current_draft(self):
        (self.root / "same.txt").write_text("same", "utf-8")
        with self.assertRaisesRegex(UserError, "内容没有变化"):
            self.draft.edit_text("same.txt", "same", "same")
        self.assertEqual(self.draft.changes(), {})
        self.assertEqual(self.draft.read_text("same.txt"), "same")

        self.draft.edit_text("same.txt", "same", "changed")
        before = self.draft.changes()
        with self.assertRaisesRegex(UserError, "内容没有变化"):
            self.draft.edit_text("same.txt", "changed", "changed")
        self.assertEqual(self.draft.changes(), before)
        self.assertEqual(self.draft.read_text("same.txt"), "changed")
        self.draft.edit_text("same.txt", "changed", "same")
        self.assertEqual(self.draft.changes(), {})
        self.assertEqual(self.draft.read_text("same.txt"), "same")

    def test_new_file_same_name_conflict_and_discard(self):
        self.draft.write_text("created.txt", "draft")
        (self.root / "created.txt").write_text("outside", "utf-8")
        self.assert_conflict("read_text", "created.txt")
        self.assert_conflict("edit_text", "created.txt", "draft", "no")
        self.assert_conflict("changes")
        self.assertEqual((self.root / "created.txt").read_text("utf-8"), "outside")
        self.draft.discard()
        self.assertEqual((self.root / "created.txt").read_text("utf-8"), "outside")

    def test_single_file_utf8_boundary_and_failed_edit_preserves_result(self):
        exact = "界" * (LIMIT // 3) + "a"
        self.draft.write_text("note.txt", exact)
        self.assertEqual(len(self.draft.read_text("note.txt").encode("utf-8")), LIMIT)
        for invalid in ("a" * (LIMIT + 1), "a" * LIMIT + "界", "bad\x00text"):
            with self.subTest(size=len(invalid)), self.assertRaises(UserError):
                self.draft.write_text("note.txt", invalid)
            self.assertEqual(self.draft.read_text("note.txt"), exact)
        self.assert_disk_original()
        self.draft.write_text("note.txt", "one one")
        with self.assertRaises(UserError):
            self.draft.edit_text("note.txt", "one", "two")
        self.assertEqual(self.draft.read_text("note.txt"), "one one")

    def test_total_capacity_exact_boundary_failure_and_revert_releases_space(self):
        full = "x" * LIMIT
        for index in range(MAX_BYTES // LIMIT):
            self.draft.write_text(f"file-{index}.txt", full)
        self.assertEqual(sum(len(v["after"].encode()) for v in self.draft.changes().values()), MAX_BYTES)
        with self.assertRaisesRegex(UserError, "2 MiB"):
            self.draft.write_text("overflow.txt", "x")
        self.assertEqual(self.draft.read_text("file-0.txt"), full)
        self.assertFalse((self.root / "overflow.txt").exists())
        self.draft.write_text("file-0.txt", "")
        self.draft.write_text("after-revert.txt", "ok")
        self.assertEqual(self.draft.read_text("after-revert.txt"), "ok")
        self.assertFalse((self.root / "after-revert.txt").exists())

    def test_file_count_exact_boundary_and_failed_update_preserves_total(self):
        for index in range(MAX_FILES):
            name = f"small-{index}.txt"
            (self.root / name).write_text("before", "utf-8")
            self.draft.write_text(name, "x")
        self.assertEqual(len(self.draft.changes()), MAX_FILES)
        with self.assertRaisesRegex(UserError, "32"):
            self.draft.write_text("small-extra.txt", "x")
        self.assertEqual(len(self.draft.changes()), MAX_FILES)
        self.draft.write_text("small-0.txt", "updated")
        self.assertEqual(self.draft.read_text("small-0.txt"), "updated")
        self.assertEqual(len(self.draft.changes()), MAX_FILES)
        self.draft.write_text("small-0.txt", "before")
        self.assertNotIn("small-0.txt", self.draft.changes())
        self.draft.write_text("small-extra.txt", "now allowed")
        self.assertEqual(self.draft.read_text("small-extra.txt"), "now allowed")


if __name__ == "__main__":
    unittest.main()
