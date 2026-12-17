"""Atomic whole-draft commits and DPAPI-backed recovery on real temporary files."""

import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from gateway.config import UserError
from gateway.workspace import inspect_folder
from gateway.workspace.draft import Draft
from gateway.workspace.history import Journal, proposal, record
from gateway.workspace.storage import ApplyError, Tree, handle


class SimulatedCrash(BaseException):
    pass


class DraftCommitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="gateway-draft-commit-")
        self.addCleanup(folder.cleanup)
        self.parent = Path(folder.name)
        self.root = self.parent / "project"
        self.root.mkdir()
        (self.parent / "config").mkdir()
        self.config = self.parent / "config" / "servers.json"
        self.spec = inspect_folder(str(self.root))
        self.journal = Journal(self.config, "ws-draft-test", self.spec)
        self.journal.load()

    def reload(self):
        journal = Journal(self.config, "ws-draft-test", self.spec)
        journal.load()
        return journal

    def test_two_existing_files_commit_reload_and_reverse(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_bytes(b"one\r\n")
        second.write_bytes("原始二\r\n".encode())
        committed = self.journal.commit_draft({
            "first.txt": {"before": "one\r\n", "after": "first\r\n"},
            "second.txt": {"before": "原始二\r\n", "after": "第二份\n"},
        })

        self.assertEqual(committed["op"], "draft")
        self.assertEqual(first.read_bytes(), b"first\r\n")
        self.assertEqual(second.read_bytes(), "第二份\n".encode())
        self.assertEqual(len(self.journal.entries), 1)
        self.assertNotIn(b"first", self.journal.path.read_bytes())

        loaded = self.reload()
        self.assertEqual(len(loaded.entries), 1)
        reverse = loaded.reverse(loaded.entries[0])
        self.assertEqual(reverse["op"], "undo_draft")
        self.assertEqual(set(reverse["before"]), {"first.txt", "second.txt"})
        loaded.commit(reverse)
        self.assertEqual(first.read_bytes(), b"one\r\n")
        self.assertEqual(second.read_bytes(), "原始二\r\n".encode())
        self.assertEqual([entry["op"] for entry in loaded.entries], ["undo_draft", "draft"])

        other = self.parent / "other"
        other.mkdir()
        other_spec = inspect_folder(str(other))
        with self.assertRaises(UserError):
            Journal(self.config, "ws-draft-test", other_spec).load()
    def test_repeated_edits_revert_and_new_empty_file_use_only_final_changes(self):
        first = self.root / "first.txt"
        reverted = self.root / "reverted.txt"
        created = self.root / "created.txt"
        first.write_bytes(b"start\r\n")
        reverted.write_bytes(b"keep\r\n")
        draft = Draft(self.spec)
        draft.write_text("first.txt", "phase1\r\n")
        draft.write_text("first.txt", "final\r\n")
        draft.write_text("reverted.txt", "temporary\r\n")
        draft.write_text("reverted.txt", "keep\r\n")
        draft.write_text("created.txt", "temporary")
        draft.write_text("created.txt", "")
        changes = draft.changes()
        self.assertEqual(set(changes), {"first.txt", "created.txt"})

        self.journal.commit_draft(changes)
        self.assertEqual(first.read_bytes(), b"final\r\n")
        self.assertEqual(reverted.read_bytes(), b"keep\r\n")
        self.assertEqual(created.read_bytes(), b"")
        self.assertEqual(len(self.journal.entries), 1)
        self.journal.commit(self.journal.reverse(self.journal.entries[0]))
        self.assertEqual(first.read_bytes(), b"start\r\n")
        self.assertEqual(reverted.read_bytes(), b"keep\r\n")
        self.assertFalse(created.exists())

    def test_empty_group_is_rejected_and_single_change_round_trips(self):
        target = self.root / "single.txt"
        target.write_bytes(b"before")
        with self.assertRaises(UserError):
            self.journal.commit_draft({})
        self.assertFalse(self.journal.path.exists())
        self.assertEqual(target.read_bytes(), b"before")

        self.journal.commit_draft({"single.txt": {"before": "before", "after": "after"}})
        self.assertEqual(target.read_bytes(), b"after")
        self.assertEqual(len(self.journal.entries), 1)
        self.journal.commit(self.journal.reverse(self.journal.entries[0]))
        self.assertEqual(target.read_bytes(), b"before")

    def test_three_or_more_files_round_trip(self):
        changes = {}
        for index in range(4):
            path = f"file-{index}.txt"
            (self.root / path).write_bytes(f"old-{index}\r\n".encode())
            changes[path] = {"before": f"old-{index}\r\n", "after": f"new-{index}\r\n"}
        self.journal.commit_draft(changes)
        for index, path in enumerate(changes):
            self.assertEqual((self.root / path).read_bytes(), f"new-{index}\r\n".encode())
        self.assertEqual(len(self.journal.entries), 1)
        self.journal.commit(self.journal.reverse(self.journal.entries[0]))
        for index, path in enumerate(changes):
            self.assertEqual((self.root / path).read_bytes(), f"old-{index}\r\n".encode())

    def test_last_existing_target_conflict_preserves_entire_group(self):
        changes = {}
        for name in ("first.txt", "middle.txt", "last.txt"):
            (self.root / name).write_text("old", "utf-8")
            changes[name] = {"before": "old", "after": "new"}
        (self.root / "last.txt").write_text("external", "utf-8")
        with self.assertRaises(UserError):
            self.journal.commit_draft(changes)
        self.assertEqual((self.root / "first.txt").read_text(), "old")
        self.assertEqual((self.root / "middle.txt").read_text(), "old")
        self.assertEqual((self.root / "last.txt").read_text(), "external")
        self.assertEqual(self.journal.entries, [])
        self.assertFalse(self.journal.path.exists())

    def test_last_new_target_occupied_preserves_entire_group(self):
        (self.root / "first.txt").write_text("old", "utf-8")
        (self.root / "occupied.txt").write_text("external", "utf-8")
        changes = {
            "first.txt": {"before": "old", "after": "new"},
            "occupied.txt": {"before": None, "after": "created"},
        }
        with self.assertRaises(UserError):
            self.journal.commit_draft(changes)
        self.assertEqual((self.root / "first.txt").read_text(), "old")
        self.assertEqual((self.root / "occupied.txt").read_text(), "external")
        self.assertEqual(self.journal.entries, [])
        self.assertFalse(self.journal.path.exists())

    def test_legacy_move_and_undo_remain_compatible(self):
        source = self.root / "source.txt"
        destination = self.root / "destination.txt"
        source.write_bytes(b"move me\r\n")
        with self.journal.tree() as tree:
            before, after = proposal(tree, "move_file", {"path": source.name, "destination": destination.name})
        self.journal.commit(record("move_file", before, after))
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), b"move me\r\n")
        reverse = self.journal.reverse(self.journal.entries[0])
        self.assertEqual(reverse["op"], "undo")
        self.journal.commit(reverse)
        self.assertEqual(source.read_bytes(), b"move me\r\n")
        self.assertFalse(destination.exists())
    def test_history_save_and_second_write_failures_restore_originals(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        changes = {
            "first.txt": {"before": "old-a", "after": "new-a"},
            "second.txt": {"before": "old-b", "after": "new-b"},
        }
        with patch.object(self.journal, "save", side_effect=OSError("history save")):
            with self.assertRaises(OSError):
                self.journal.commit_draft(changes)
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "old-b")
        self.assertEqual(self.journal.entries, [])

        original_write = Tree._write
        calls = []

        def fail_second_write(tree, name, old, new):
            calls.append(name)
            if len(calls) == 2:
                raise OSError("second file write")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", fail_second_write):
            with self.assertRaises(OSError):
                self.journal.commit_draft(changes)
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "old-b")
        self.assertEqual(self.journal.entries, [])
        self.assertIsNone(self.journal.recovery)
        loaded = self.reload()
        self.assertEqual(loaded.entries, [])
        self.assertIsNone(loaded.recovery)
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))

    def test_final_history_save_failure_rolls_back_all_written_files(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        original_save = self.journal.save
        calls = 0

        def fail_final_save(entries):
            nonlocal calls
            calls += 1
            if entries and not entries[0].get("pending"):
                raise OSError("final history save")
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=fail_final_save):
            with self.assertRaises(OSError):
                self.journal.commit_draft({
                    "first.txt": {"before": "old-a", "after": "new-a"},
                    "second.txt": {"before": "old-b", "after": "new-b"},
                })
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "old-b")
        self.assertEqual(self.journal.entries, [])
        self.assertIsNone(self.journal.recovery)
        self.assertEqual(self.reload().entries, [])
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))

    def test_restore_midway_failure_is_compensated_and_can_be_retried(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        self.journal.commit_draft({
            "first.txt": {"before": "old-a", "after": "new-a"},
            "second.txt": {"before": "old-b", "after": "new-b"},
        })
        original_write = Tree._write
        calls = 0

        def fail_second_write(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("restore write")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", fail_second_write):
            with self.assertRaises(OSError):
                self.journal.commit(self.journal.reverse(self.journal.entries[0]))
        self.assertEqual(first.read_text(), "new-a")
        self.assertEqual(second.read_text(), "new-b")
        self.assertEqual([entry["op"] for entry in self.journal.entries], ["draft"])
        self.assertIsNone(self.journal.recovery)
        loaded = self.reload()
        self.assertEqual([entry["op"] for entry in loaded.entries], ["draft"])
        self.assertIsNone(loaded.recovery)
        loaded.commit(loaded.reverse(loaded.entries[0]))
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "old-b")
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))

    def test_rollback_conflict_keeps_reloadable_encrypted_recovery(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        original_write = Tree._write
        calls = 0

        def fail_and_modify_first(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                first.write_text("external", "utf-8")
                raise OSError("second file write")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", fail_and_modify_first):
            with self.assertRaises(ApplyError) as caught:
                self.journal.commit_draft({
                    "first.txt": {"before": "old-a", "after": "new-a"},
                    "second.txt": {"before": "old-b", "after": "new-b"},
                })
        self.assertEqual(caught.exception.unrecovered, ("first.txt",))
        self.assertEqual(first.read_text(), "external")
        self.assertEqual(second.read_text(), "old-b")
        self.assertEqual(self.journal.entries, [])
        self.assertEqual(self.journal.recovery["op"], "draft")
        self.assertTrue(self.journal.recovery["pending"])

        loaded = self.reload()
        self.assertEqual(loaded.entries, [])
        self.assertEqual(loaded.recovery["op"], "draft")
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertEqual(first.read_text(), "external")
        first.write_text("new-a", "utf-8")
        self.assertEqual(loaded.recover(), {"recovered": ["first.txt"]})
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "old-b")
        self.assertIsNone(loaded.recovery)
        self.assertEqual(loaded.entries, [])
        self.assertIsNone(self.reload().recovery)
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))
    def test_new_file_is_removed_when_later_write_fails(self):
        created = self.root / "created.txt"
        existing = self.root / "existing.txt"
        existing.write_text("old", "utf-8")
        original_write = Tree._write
        calls = 0

        def fail_second_write(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("later write")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", fail_second_write):
            with self.assertRaises(OSError):
                self.journal.commit_draft({
                    "created.txt": {"before": None, "after": ""},
                    "existing.txt": {"before": "old", "after": "new"},
                })
        self.assertFalse(created.exists())
        self.assertEqual(existing.read_text(), "old")
        self.assertEqual(self.journal.entries, [])
        self.assertIsNone(self.journal.recovery)
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))

    def test_late_conflict_is_detected_per_item_and_compensated(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        original_write = Tree._write
        calls = 0

        def modify_second_during_write(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                second.write_text("external", "utf-8")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", modify_second_during_write):
            with self.assertRaises(UserError):
                self.journal.commit_draft({
                    "first.txt": {"before": "old-a", "after": "new-a"},
                    "second.txt": {"before": "old-b", "after": "new-b"},
                })
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "external")
        self.assertEqual(self.journal.entries, [])
        self.assertIsNone(self.journal.recovery)
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))

    def test_restore_preflight_conflict_keeps_all_modified_files(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        self.journal.commit_draft({
            "first.txt": {"before": "old-a", "after": "new-a"},
            "second.txt": {"before": "old-b", "after": "new-b"},
        })
        second.write_text("external", "utf-8")
        with self.assertRaises(UserError):
            self.journal.commit(self.journal.reverse(self.journal.entries[0]))
        self.assertEqual(first.read_text(), "new-a")
        self.assertEqual(second.read_text(), "external")
        self.assertEqual([entry["op"] for entry in self.journal.entries], ["draft"])
        self.assertIsNone(self.journal.recovery)
        second.write_text("new-b", "utf-8")
        self.journal.commit(self.journal.reverse(self.journal.entries[0]))
        self.assertEqual(first.read_text(), "old-a")
        self.assertEqual(second.read_text(), "old-b")
    def test_unexecuted_paths_never_restore_or_block_applied_paths(self):
        first = self.root / "a.txt"
        second = self.root / "b.txt"
        third = self.root / "c.txt"
        fourth = self.root / "d.txt"
        for path in (first, second, fourth):
            path.write_text("old", "utf-8")
        original_write = Tree._write
        calls = 0

        def fail_second_and_rollback(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls in (2, 3):
                raise OSError("occupied")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", fail_second_and_rollback):
            with self.assertRaises(ApplyError):
                self.journal.commit_draft({
                    "a.txt": {"before": "old", "after": "new"},
                    "b.txt": {"before": "old", "after": "new"},
                    "c.txt": {"before": None, "after": ""},
                    "d.txt": {"before": "old", "after": "new"},
                })
        second.write_text("new", "utf-8")
        third.write_bytes(b"")
        fourth.write_text("external", "utf-8")
        loaded = self.reload()
        self.assertEqual(loaded.recover(), {"recovered": ["a.txt"]})
        self.assertEqual(first.read_text(), "old")
        self.assertEqual(second.read_text(), "new")
        self.assertTrue(third.exists())
        self.assertEqual(third.read_bytes(), b"")
        self.assertEqual(fourth.read_text(), "external")
        self.assertIsNone(loaded.recovery)

    def test_interrupted_unknown_write_is_retained_without_deleting_external_file(self):
        first = self.root / "a.txt"
        second = self.root / "b.txt"
        first.write_text("old-a", "utf-8")
        original_write = Tree._write
        calls = 0

        def crash_at_second(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise SimulatedCrash()
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", crash_at_second):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({
                    "a.txt": {"before": "old-a", "after": "new-a"},
                    "b.txt": {"before": None, "after": ""},
                })
        second.write_bytes(b"")
        loaded = self.reload()
        with self.assertRaises(ApplyError) as caught:
            loaded.recover()
        self.assertEqual(caught.exception.unrecovered, ("b.txt",))
        self.assertEqual(first.read_text(), "old-a")
        self.assertTrue(second.exists())
        self.assertIsNotNone(loaded.recovery)
        second.unlink()
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertIsNone(loaded.recovery)

    def test_cleanup_error_after_successful_replace_cannot_split_group(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        original_unlink = Path.unlink
        orphaned = 0

        def fail_second_orphan_cleanup(path, *args, **kwargs):
            nonlocal orphaned
            if path.parent == self.root and path.name.startswith(".gateway-tmp-") and not path.exists():
                orphaned += 1
                if orphaned == 2:
                    raise PermissionError("cleanup after replace")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_second_orphan_cleanup):
            self.journal.commit_draft({
                "first.txt": {"before": "old-a", "after": "new-a"},
                "second.txt": {"before": "old-b", "after": "new-b"},
            })
            self.assertEqual(first.read_text(), "new-a")
            self.assertEqual(second.read_text(), "new-b")
            self.assertEqual(len(self.journal.entries), 1)
            self.journal.commit(self.journal.reverse(self.journal.entries[0]))
            self.assertEqual(first.read_text(), "old-a")
            self.assertEqual(second.read_text(), "old-b")
        self.assertFalse(list(self.root.glob(".gateway-tmp-*")))
    def test_applied_progress_save_failure_reloads_as_unknown(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        original_save = self.journal.save
        injected = False

        def fail_first_applied_progress(entries):
            nonlocal injected
            pending = entries[0]
            progress = pending.get("progress", {}) if pending.get("pending") else {}
            if not injected and progress.get("first.txt", {}).get("state") == "applied":
                injected = True
                raise OSError("applied progress save")
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=fail_first_applied_progress):
            with self.assertRaises(ApplyError):
                self.journal.commit_draft({
                    "first.txt": {"before": "old-a", "after": "new-a"},
                    "second.txt": {"before": "old-b", "after": "new-b"},
                })
        self.assertEqual(first.read_text(), "new-a")
        self.assertEqual(second.read_text(), "old-b")
        loaded = self.reload()
        self.assertEqual(loaded.recovery["progress"]["first.txt"]["state"], "writing")
        self.assertEqual(loaded.recovery["progress"]["second.txt"]["state"], "planned")
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertEqual(first.read_text(), "new-a")
        first.write_text("old-a", "utf-8")
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertIsNone(loaded.recovery)

    def test_legacy_pending_without_progress_never_guesses_from_content(self):
        first = self.root / "first.txt"
        second = self.root / "second.txt"
        first.write_text("old-a", "utf-8")
        pending = record("draft", {"first.txt": "old-a", "second.txt": None}, {"first.txt": "new-a", "second.txt": ""})
        pending["pending"] = True
        self.journal.save([pending])
        first.write_text("new-a", "utf-8")
        second.write_bytes(b"")
        loaded = self.reload()
        self.assertEqual(loaded.recovery["progress"]["first.txt"]["state"], "legacy_unknown")
        with self.assertRaises(ApplyError) as caught:
            loaded.recover()
        self.assertEqual(set(caught.exception.unrecovered), {"first.txt", "second.txt"})
        self.assertEqual(first.read_text(), "new-a")
        self.assertTrue(second.exists())
        self.assertIsNotNone(loaded.recovery)
    def test_recovery_retry_keeps_completed_items_and_pending_until_done(self):
        created = self.root / "a.txt"
        modified = self.root / "b.txt"
        modified.write_text("old", "utf-8")
        original_save = self.journal.save

        def crash_before_success(entries):
            if entries and not entries[0].get("pending"):
                raise SimulatedCrash()
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=crash_before_success):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({
                    "a.txt": {"before": None, "after": ""},
                    "b.txt": {"before": "old", "after": "new"},
                })
        loaded = self.reload()
        with handle(modified, read=True):
            with self.assertRaises(UserError):
                loaded.recover()
        self.assertIsNotNone(loaded.recovery)
        retried = self.reload()
        self.assertEqual(retried.recover(), {"recovered": ["b.txt"]})
        self.assertFalse(created.exists())
        self.assertEqual(modified.read_text(), "old")
        self.assertIsNone(retried.recovery)
        self.assertIsNone(self.reload().recovery)

    def test_automatic_rollback_rechecks_written_identity(self):
        created = self.root / "a.txt"
        modified = self.root / "b.txt"
        modified.write_text("old", "utf-8")
        external = self.parent / "external-empty"
        external.write_bytes(b"")
        original_write = Tree._write
        calls = 0
        changed_identity = False

        def replace_created_before_second(tree, name, old, new):
            nonlocal calls, changed_identity
            calls += 1
            if calls == 2:
                previous = tree.file_identity("a.txt")
                os.replace(external, created)
                changed_identity = previous != tree.file_identity("a.txt")
                raise OSError("occupied second")
            return original_write(tree, name, old, new)

        with patch.object(Tree, "_write", replace_created_before_second):
            with self.assertRaises(ApplyError):
                self.journal.commit_draft({
                    "a.txt": {"before": None, "after": ""},
                    "b.txt": {"before": "old", "after": "new"},
                })
        self.assertTrue(changed_identity)
        self.assertTrue(created.exists())
        self.assertEqual(created.read_bytes(), b"")
        self.assertEqual(modified.read_text(), "old")
        loaded = self.reload()
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertTrue(created.exists())
        preserved = self.parent / "preserved-empty"
        os.replace(created, preserved)
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertTrue(preserved.exists())
        self.assertIsNone(loaded.recovery)

    def test_reload_restore_rechecks_identity_after_restoring_progress_saved(self):
        first = self.root / "a.txt"
        second = self.root / "b.txt"
        first.write_text("old-a", "utf-8")
        second.write_text("old-b", "utf-8")
        original_save = self.journal.save

        def crash_before_success(entries):
            if entries and not entries[0].get("pending"):
                raise SimulatedCrash()
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=crash_before_success):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({
                    "a.txt": {"before": "old-a", "after": "new-a"},
                    "b.txt": {"before": "old-b", "after": "new-b"},
                })
        loaded = self.reload()
        external = self.parent / "external-same-content"
        external.write_text("new-a", "utf-8")
        loaded_save = loaded.save
        replaced = False

        def replace_after_restoring_saved(entries):
            nonlocal replaced
            result = loaded_save(entries)
            progress = entries[0].get("progress", {}) if entries and entries[0].get("pending") else {}
            if not replaced and progress.get("a.txt", {}).get("state") == "restoring":
                with loaded.tree() as tree:
                    previous = tree.file_identity("a.txt")
                    os.replace(external, first)
                    self.assertNotEqual(previous, tree.file_identity("a.txt"))
                replaced = True
            return result

        with patch.object(loaded, "save", side_effect=replace_after_restoring_saved):
            with self.assertRaises(ApplyError) as caught:
                loaded.recover()
        self.assertTrue(replaced)
        self.assertIn("a.txt", caught.exception.unrecovered)
        self.assertEqual(first.read_text(), "new-a")
        self.assertEqual(second.read_text(), "old-b")
        self.assertIsNotNone(loaded.recovery)
        preserved = self.parent / "preserved-same-content"
        os.replace(first, preserved)
        first.write_text("old-a", "utf-8")
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertEqual(preserved.read_text(), "new-a")
        self.assertIsNone(loaded.recovery)
    def test_recover_enforces_approved_path_action_cap(self):
        first = self.root / "a.txt"
        first.write_text("old-a", "utf-8")
        original_save = self.journal.save

        def crash_before_success(entries):
            if entries and not entries[0].get("pending"):
                raise SimulatedCrash()
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=crash_before_success):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({
                    "a.txt": {"before": "old-a", "after": "new-a"},
                    "empty.txt": {"before": None, "after": ""},
                })
        loaded = self.reload()
        with self.assertRaises(ApplyError) as caught:
            loaded.recover([{"path": "a.txt", "action": "restore"}])
        self.assertIn("empty.txt", caught.exception.unrecovered)
        self.assertEqual(first.read_text("utf-8"), "new-a")
        self.assertTrue((self.root / "empty.txt").exists())
        self.assertIsNotNone(loaded.recovery)
        approved = loaded.recovery_preview()["files"]
        self.assertEqual(
            {item["path"]: item["action"] for item in approved},
            {"a.txt": "restore", "empty.txt": "remove"},
        )
        self.assertEqual(loaded.recover(approved), {"recovered": ["a.txt", "empty.txt"]})
        self.assertEqual(first.read_text("utf-8"), "old-a")
        self.assertFalse((self.root / "empty.txt").exists())
        self.assertIsNone(loaded.recovery)

    def test_restore_rechecks_identity_between_final_check_and_replace(self):
        first = self.root / "a.txt"
        first.write_text("old-a", "utf-8")
        original_save = self.journal.save

        def crash_before_success(entries):
            if entries and not entries[0].get("pending"):
                raise SimulatedCrash()
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=crash_before_success):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({"a.txt": {"before": "old-a", "after": "new-a"}})
        loaded = self.reload()
        external = self.parent / "external-after-final-check"
        external.write_text("new-a", "utf-8")
        original_check = Tree._check_write
        calls = 0
        replaced = False

        def replace_after_final_check(tree, name, old):
            nonlocal calls, replaced
            result = original_check(tree, name, old)
            if name == "a.txt" and old == "new-a":
                calls += 1
                if calls == 2:
                    previous = tree.file_identity(name)
                    os.replace(external, first)
                    self.assertNotEqual(previous, tree.file_identity(name))
                    replaced = True
            return result

        with patch.object(Tree, "_check_write", replace_after_final_check):
            with self.assertRaises(ApplyError) as caught:
                loaded.recover()
        self.assertTrue(replaced)
        self.assertIn("a.txt", caught.exception.unrecovered)
        self.assertEqual(first.read_text("utf-8"), "new-a")
        self.assertIsNotNone(loaded.recovery)
        preserved = self.parent / "preserved-after-final-check"
        os.replace(first, preserved)
        first.write_text("old-a", "utf-8")
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertEqual(preserved.read_text("utf-8"), "new-a")

    def test_restore_delete_rechecks_identity_between_final_check_and_unlink(self):
        created = self.root / "a.txt"
        original_save = self.journal.save

        def crash_before_success(entries):
            if entries and not entries[0].get("pending"):
                raise SimulatedCrash()
            return original_save(entries)

        with patch.object(self.journal, "save", side_effect=crash_before_success):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({"a.txt": {"before": None, "after": ""}})
        loaded = self.reload()
        external = self.parent / "external-before-unlink"
        external.write_bytes(b"")
        original_check = Tree._check_write
        calls = 0
        replaced = False

        def replace_after_final_check(tree, name, old):
            nonlocal calls, replaced
            result = original_check(tree, name, old)
            if name == "a.txt" and old == "":
                calls += 1
                if calls == 2:
                    previous = tree.file_identity(name)
                    os.replace(external, created)
                    self.assertNotEqual(previous, tree.file_identity(name))
                    replaced = True
            return result

        with patch.object(Tree, "_check_write", replace_after_final_check):
            with self.assertRaises(ApplyError) as caught:
                loaded.recover()
        self.assertTrue(replaced)
        self.assertIn("a.txt", caught.exception.unrecovered)
        self.assertTrue(created.exists())
        self.assertEqual(created.read_bytes(), b"")
        self.assertIsNotNone(loaded.recovery)
        os.replace(created, self.parent / "preserved-before-unlink")
        self.assertEqual(loaded.recover(), {"recovered": []})

    def test_empty_file_identity_after_external_replace_is_not_used_for_rollback(self):
        created = self.root / "a.txt"
        modified = self.root / "b.txt"
        modified.write_bytes(b"old\r\n")
        external = self.parent / "external-empty"
        external.write_bytes(b"")
        original_write = Tree._write
        calls = 0

        def replace_after_real_write(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("second occupied")
            result = original_write(tree, name, old, new)
            if calls == 1:
                previous = tree.file_identity("a.txt")
                os.replace(external, created)
                self.assertNotEqual(previous, tree.file_identity("a.txt"))
            return result

        with patch.object(Tree, "_write", replace_after_real_write):
            with self.assertRaises(ApplyError):
                self.journal.commit_draft({
                    "a.txt": {"before": None, "after": ""},
                    "b.txt": {"before": "old\r\n", "after": "new"},
                })
        self.assertTrue(created.exists())
        self.assertEqual(created.read_bytes(), b"")
        self.assertEqual(modified.read_bytes(), b"old\r\n")
        loaded = self.reload()
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertTrue(created.exists())
        os.replace(created, self.parent / "preserved-empty")
        self.assertEqual(loaded.recover(), {"recovered": []})

    def test_empty_file_identity_after_external_replace_is_not_used_for_interrupted_recovery(self):
        created = self.root / "a.txt"
        external = self.parent / "external-empty-recovery"
        external.write_bytes(b"")
        original_write = Tree._write
        original_save = self.journal.save

        def replace_after_real_write(tree, name, old, new):
            result = original_write(tree, name, old, new)
            previous = tree.file_identity("a.txt")
            os.replace(external, created)
            self.assertNotEqual(previous, tree.file_identity("a.txt"))
            return result

        def crash_after_applied_saved(entries):
            result = original_save(entries)
            progress = entries[0].get("progress", {}) if entries and entries[0].get("pending") else {}
            if progress.get("a.txt", {}).get("state") == "applied":
                raise SimulatedCrash()
            return result

        with patch.object(Tree, "_write", replace_after_real_write), patch.object(
            self.journal, "save", side_effect=crash_after_applied_saved
        ):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({
                    "a.txt": {"before": None, "after": ""},
                    "b.txt": {"before": None, "after": "later"},
                })
        loaded = self.reload()
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertTrue(created.exists())
        self.assertEqual(created.read_bytes(), b"")
        os.replace(created, self.parent / "preserved-empty-recovery")
        self.assertEqual(loaded.recover(), {"recovered": []})

    def test_nonempty_file_identity_after_external_replace_is_not_used_for_rollback(self):
        first = self.root / "a.txt"
        second = self.root / "b.txt"
        first.write_bytes(b"first\r\n")
        second.write_bytes(b"old\r\n")
        external = self.parent / "external-nonempty"
        external.write_bytes(b"second\n")
        original_write = Tree._write
        calls = 0

        def replace_after_real_write(tree, name, old, new):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("second occupied")
            result = original_write(tree, name, old, new)
            if calls == 1:
                previous = tree.file_identity("a.txt")
                os.replace(external, first)
                self.assertNotEqual(previous, tree.file_identity("a.txt"))
            return result

        with patch.object(Tree, "_write", replace_after_real_write):
            with self.assertRaises(ApplyError):
                self.journal.commit_draft({
                    "a.txt": {"before": "first\r\n", "after": "second\n"},
                    "b.txt": {"before": "old\r\n", "after": "new"},
                })
        self.assertEqual(first.read_bytes(), b"second\n")
        self.assertEqual(second.read_bytes(), b"old\r\n")
        loaded = self.reload()
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertEqual(first.read_bytes(), b"second\n")
        preserved = self.parent / "preserved-nonempty"
        os.replace(first, preserved)
        first.write_bytes(b"first\r\n")
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertEqual(preserved.read_bytes(), b"second\n")

    def test_nonempty_file_identity_after_external_replace_is_not_used_for_interrupted_recovery(self):
        first = self.root / "a.txt"
        first.write_bytes(b"first\r\n")
        keep = self.root / "keep.txt"
        keep.write_text("old", "utf-8")
        self.journal.commit_draft({"keep.txt": {"before": "old", "after": "kept"}})
        external = self.parent / "external-nonempty-recovery"
        external.write_bytes(b"second\n")
        original_write = Tree._write
        original_save = self.journal.save

        def replace_after_real_write(tree, name, old, new):
            result = original_write(tree, name, old, new)
            previous = tree.file_identity("a.txt")
            os.replace(external, first)
            self.assertNotEqual(previous, tree.file_identity("a.txt"))
            return result

        def crash_after_applied_saved(entries):
            result = original_save(entries)
            progress = entries[0].get("progress", {}) if entries and entries[0].get("pending") else {}
            if progress.get("a.txt", {}).get("state") == "applied":
                raise SimulatedCrash()
            return result

        with patch.object(Tree, "_write", replace_after_real_write), patch.object(
            self.journal, "save", side_effect=crash_after_applied_saved
        ):
            with self.assertRaises(SimulatedCrash):
                self.journal.commit_draft({
                    "a.txt": {"before": "first\r\n", "after": "second\n"},
                    "b.txt": {"before": None, "after": "later"},
                })
        loaded = self.reload()
        with self.assertRaises(ApplyError):
            loaded.recover()
        self.assertEqual(first.read_bytes(), b"second\n")
        self.assertEqual([entry["op"] for entry in loaded.entries], ["draft"])
        preserved = self.parent / "preserved-nonempty-recovery"
        os.replace(first, preserved)
        first.write_bytes(b"first\r\n")
        self.assertEqual(loaded.recover(), {"recovered": []})
        self.assertEqual(preserved.read_bytes(), b"second\n")
        self.assertEqual([entry["op"] for entry in loaded.entries], ["draft"])


if __name__ == "__main__":
    unittest.main()
