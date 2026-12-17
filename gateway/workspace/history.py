"""Local-only change review. Snapshots are bound to one workspace, never served via MCP."""

import hashlib
import json
import os
import secrets
import tempfile
from datetime import datetime
from ntpath import normcase
from pathlib import Path

from ..config import UserError
from .storage import LIMIT, STALE, ApplyError, Tree

GROUP_OPS = {"draft", "undo_draft"}
KEEP_ID = object()


def proposal(tree, op, args):
    if op == "request_tests":
        tree.locate("tests", folder=True)
        return {}, {}
    path = args["path"]
    old = tree.snapshot(path)
    before = {path: old}
    if op == "make_directory":
        if old is not None:
            raise UserError("目标已存在。")
        return before, {path: True}
    if old is True or (old is None and op != "write_text"):
        raise UserError("请选择现有的 UTF-8 文本文件。")
    if op == "trash_file":
        return before, {path: None}
    if op in ("move_file", "copy_file"):
        dest = args["destination"]
        if tree.snapshot(dest) is not None:
            raise UserError("目标已存在，请使用新名称。")
        if op == "move_file":
            return {path: old, dest: None}, {path: None, dest: old}
        return {dest: None}, {dest: old}
    if op == "write_text":
        new = args["text"]
    elif op == "edit_text":
        if old.count(args["find"]) != 1:
            raise UserError("请提供只匹配一次的原文。")
        new = old.replace(args["find"], args["replacement"], 1)
    else:
        raise UserError("未知操作。")
    if "\x00" in new or len(new.encode("utf-8")) > LIMIT:
        raise UserError("只支持不超过 256 KiB 的 UTF-8 文本。")
    if new == old:
        raise UserError("内容没有变化。")
    return before, {path: new}


def diff(before, after):
    # Linear-time common prefix/suffix. Do not run quadratic sequence matching on untrusted text.
    lines = []
    for name, old in before.items():
        new = after[name]
        if True in (old, new):
            lines.append(("+ " if new else "- ") + name + "/")
            continue
        a = (old or "").splitlines(keepends=True)
        b = (new or "").splitlines(keepends=True)
        common = min(len(a), len(b))
        i = j = 0
        while i < common and a[i] == b[i]:
            i += 1
        while i + j < common and a[-1 - j] == b[-1 - j]:
            j += 1
        lines.append(f"@@ {name} · 第 {i + 1} 行 @@")
        for sign, group in [("- ", a), ("+ ", b)]:
            for line in group[i : len(group) - j]:
                lines.append(
                    sign
                    + line.removesuffix("\n").replace("\r", "␍")
                    + ("" if line.endswith("\n") else " [无换行]")
                )
            if not group and (old if sign == "- " else new) == "":
                lines.append(sign + "[空文件]")
    return "\n".join(lines)


def record(op, before, after, source=None):
    return {
        "id": secrets.token_hex(12),
        "op": op,
        "time": datetime.now().strftime("%m-%d %H:%M:%S"),
        "before": before,
        "after": after,
        "source": source,
    }


def summary(change):
    return {**{k: change[k] for k in ("id", "op", "time", "source")}, "paths": list(change["before"])}


class Journal:
    """One DPAPI-protected undo stack per directory. Write recovery data before changing a file."""

    def __init__(self, config, sid, spec):
        self.path = config.parent / ".state" / f"undo-{sid}.bin"
        self.spec = spec
        self.entries = []
        self.recovery = None
        self.loaded = False
        self.load_failed = False
        self.recovery_revision = 0

    def tree(self):
        return Tree(self.spec.path, self.spec.identity)

    def load(self):
        self.loaded = False
        self.load_failed = False
        self.recovery_revision += 1
        try:
            self._load()
        except Exception:
            self.load_failed = True
            raise
        self.loaded = True

    def load_if_present(self):
        if self.path.exists():
            return self.load()
        self.entries = []
        self.recovery = None
        self.loaded = True
        self.load_failed = False
        self.recovery_revision += 1

    def _load(self):
        import win32crypt

        self.entries = []
        self.recovery = None
        with self.tree():
            if self.path.exists():
                raw = win32crypt.CryptUnprotectData(self.path.read_bytes(), None, None, None, 1)[1]
                content = json.loads(raw)
                if content["root"] != self.spec.identity:
                    raise UserError("历史记录与当前目录不匹配。")
                saved = content["entries"]
                pending = [entry for entry in saved if entry.get("pending")]
                if len(pending) > 1:
                    raise UserError("历史记录包含多笔未完成的整组操作。")
                self.entries = [entry for entry in saved if not entry.get("pending")]
                self.recovery = pending[0] if pending else None
                if self.recovery:
                    progress = self.recovery.get("progress")
                    if not isinstance(progress, dict):
                        progress = self.recovery["progress"] = {}
                    for name in self.recovery["before"]:
                        item = progress.get(name)
                        if not isinstance(item, dict) or item.get("state") not in {
                            "planned", "writing", "applied", "restoring", "restored"
                        }:
                            progress[name] = {"state": "legacy_unknown", "before_id": None, "after_id": None}
                        else:
                            item.setdefault("before_id", None)
                            item.setdefault("after_id", None)

    def save(self, entries):
        import win32crypt

        if entries and entries[0].get("pending"):
            self.recovery_revision += 1
        raw = json.dumps({"root": self.spec.identity, "entries": entries}, ensure_ascii=False).encode()
        data = win32crypt.CryptProtectData(raw, None, None, None, None, 1)
        self.path.parent.mkdir(exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            tmp = None
        finally:
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)

    def recovery_fingerprint(self):
        if not self.recovery:
            return None
        raw = json.dumps(
            self.recovery, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def recovery_preview(self):
        if not self.recovery:
            return {"count": 0, "files": [], "revision": None}
        change = self.recovery
        files = []
        with self.tree() as tree:
            for name, final in change["after"].items():
                original = change["before"][name]
                item = change["progress"][name]
                state = item["state"]
                if state in ("planned", "restored"):
                    continue
                if state in ("legacy_unknown", "unknown"):
                    files.append({"path": name, "action": "review"})
                    continue
                current = tree.snapshot(name)
                current_id = tree.file_identity(name)
                if (original is None and current is None) or (
                    original is not None and current == original
                ):
                    continue
                if state == "writing" and current_id == item["before_id"]:
                    continue
                if (
                    state in ("applied", "restoring")
                    and current_id == item["after_id"]
                    and current == final
                ):
                    files.append({"path": name, "action": "remove" if original is None else "restore"})
                else:
                    files.append({"path": name, "action": "review"})
        return {
            "count": len(files),
            "files": files,
            "revision": self.recovery_fingerprint(),
        }

    def commit_draft(self, changes):
        if not isinstance(changes, dict) or not changes:
            raise UserError("空草稿没有可提交的修改。")
        if len(changes) > 32:
            raise UserError("每组最多提交 32 个文件。")
        before, after = {}, {}
        seen = set()
        total = 0
        for path, change in changes.items():
            if not isinstance(path, str) or not isinstance(change, dict) or set(change) != {"before", "after"}:
                raise UserError("草稿差异格式无效。")
            old, new = change["before"], change["after"]
            if old is True or not isinstance(new, str) or (old is not None and not isinstance(old, str)):
                raise UserError("整组草稿只支持修改或新建 UTF-8 文本文件。")
            if old == new:
                raise UserError("草稿中包含没有变化的文件。")
            if "\x00" in new or len(new.encode("utf-8")) > LIMIT:
                raise UserError("只支持不超过 256 KiB 的 UTF-8 文本。")
            folded = normcase(path)
            if folded in seen:
                raise UserError("同一路径不能出现多份修改。")
            seen.add(folded)
            total += len(new.encode("utf-8"))
            if total > 2 * 1024 * 1024:
                raise UserError("整组修改后的文本合计不能超过 2 MiB。")
            before[path], after[path] = old, new
        return self._commit_group(record("draft", before, after))

    def _commit_group(self, change):
        previous = self.entries
        if self.recovery:
            raise UserError("请先完成或撤销未完成的整组恢复。")
        committed = {**change, "time": datetime.now().strftime("%m-%d %H:%M:%S")}
        pending = {**committed, "pending": True, "progress": {}}
        entries = [committed, *previous[:19]]
        pending_saved = False
        applied = []

        def save_progress(name, state, after_id=KEEP_ID):
            item = pending["progress"][name]
            item["state"] = state
            if after_id is not KEEP_ID:
                item["after_id"] = after_id
            self.save([pending, *previous])

        try:
            with self.tree() as tree:
                tree.check_group(change["before"], change["after"])
                for name in change["before"]:
                    pending["progress"][name] = {
                        "state": "planned",
                        "before_id": tree.file_identity(name),
                        "after_id": None,
                    }
                self.save([pending, *previous])
                pending_saved = True
                try:
                    applied = tree.apply(change["before"], change["after"], group=True, progress=save_progress)
                    self.save(entries)
                except ApplyError:
                    raise
                except Exception:
                    if applied:
                        identities = {name: pending["progress"][name]["after_id"] for name in applied}
                        tree.rollback(change["before"], change["after"], applied, save_progress, identities)
                    raise
        except ApplyError:
            if pending_saved:
                self.recovery = pending
            raise
        except Exception as exc:
            if pending_saved:
                try:
                    self.save(previous)
                except Exception as cleanup_error:
                    self.recovery = pending
                    raise UserError("整组操作未成功，加密恢复依据仍已保留，请重载后恢复。") from cleanup_error
            self.entries = previous
            raise
        self.entries = entries
        self.recovery = None
        return committed

    def recover(self, approved=None):
        if not self.recovery:
            return None
        change = self.recovery
        previous = self.entries
        pending = change
        restored = []
        approved_actions = None if approved is None else {
            item["path"]: item["action"] for item in approved
        }

        def save_progress(name, state, after_id=KEEP_ID):
            item = pending["progress"][name]
            item["state"] = state
            if after_id is not KEEP_ID:
                item["after_id"] = after_id
            self.save([pending, *previous])

        try:
            with self.tree() as tree:
                candidates = []
                unresolved = []
                actual_actions = {}
                state_updates = []
                for name, final in change["after"].items():
                    original = change["before"][name]
                    item = pending["progress"][name]
                    state = item["state"]
                    if state in ("planned", "restored"):
                        continue
                    if state in ("legacy_unknown", "unknown"):
                        actual_actions[name] = "review"
                        unresolved.append(name)
                        continue
                    current = tree.snapshot(name)
                    current_id = tree.file_identity(name)
                    if (original is None and current is None) or (
                        original is not None and current == original
                    ):
                        state_updates.append((item, "restored"))
                    elif state == "writing" and current_id == item["before_id"]:
                        state_updates.append((item, "planned"))
                    elif state in ("applied", "restoring") and current_id == item["after_id"] and current == final:
                        actual_actions[name] = "remove" if original is None else "restore"
                        candidates.append(name)
                    else:
                        actual_actions[name] = "review"
                        unresolved.append(name)
                if approved_actions is not None and actual_actions != approved_actions:
                    changed = [
                        name
                        for name in set(actual_actions) | set(approved_actions)
                        if actual_actions.get(name) != approved_actions.get(name)
                    ]
                    raise ApplyError(changed)
                for item, state in state_updates:
                    item["state"] = state
                for name in candidates:
                    final = change["after"][name]
                    original = change["before"][name]
                    item = pending["progress"][name]
                    save_progress(name, "restoring")
                    try:
                        tree._write_with_identity(name, final, original, item["after_id"])
                    except Exception:
                        try:
                            current = tree.snapshot(name)
                            current_id = tree.file_identity(name)
                        except Exception:
                            unresolved.append(name)
                            continue
                        if (original is None and current is None) or (original is not None and current == original):
                            save_progress(name, "restored")
                            restored.append(name)
                        else:
                            save_progress(name, "applied" if current_id == item["after_id"] and current == final else "restoring")
                            unresolved.append(name)
                    else:
                        save_progress(name, "restored")
                        restored.append(name)
                if unresolved:
                    self.save([pending, *previous])
                    raise ApplyError(unresolved)
                self.save(previous)
        except ApplyError:
            self.recovery = pending
            raise
        except Exception as exc:
            self.recovery = pending
            raise UserError("整组恢复尚未完成，加密恢复依据仍已保留。") from exc
        self.recovery = None
        return {"recovered": restored}

    def commit(self, change):
        if self.recovery:
            raise UserError("请先完成或撤销未完成的整组恢复。")
        if change["op"] in GROUP_OPS:
            return self._commit_group(change)
        previous = self.entries
        with self.tree() as tree:
            if change["op"] == "copy_file" and tree.snapshot(change["source"]) != next(
                iter(change["after"].values())
            ):
                raise UserError(STALE)
            # Pending rows show submission time. The undo log tracks when the edit was approved.
            committed = {**change, "time": datetime.now().strftime("%m-%d %H:%M:%S")}
            entries = [committed, *previous[:19]]
            self.save(entries)
            try:
                tree.apply(change["before"], change["after"])
            except Exception:
                self.save(previous)
                raise
            self.entries = entries

    def reverse(self, entry):
        if entry["op"] in GROUP_OPS:
            return record("undo_draft", entry["after"], entry["before"])
        before = entry["after"]
        # Show the actual direction of a reversed move in both review and history.
        if len(before) == 2:
            before = {k: before[k] for k in reversed(before)}
        return record("undo", before, entry["before"])
