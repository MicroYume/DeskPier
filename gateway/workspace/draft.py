"""In-memory text drafts. Validate against real files but never write to the workspace."""

from copy import deepcopy
from ntpath import normcase

from ..config import UserError
from .history import proposal
from .storage import LIMIT, STALE, Tree

MAX_FILES = 32
MAX_BYTES = 2 * 1024 * 1024


class Draft:
    """Changes belong to one Folder identity and one in-memory instance."""

    def __init__(self, folder):
        self.folder = folder.model_copy(deep=True)
        self._entries = {}
        self._discarded = False
        self.revision = 0

    def _active(self):
        if self._discarded:
            raise UserError("草稿已丢弃，请新建草稿。")

    def _tree(self):
        return Tree(self.folder.path, self.folder.identity)

    def _locate(self, tree, path):
        # Preserve the first legal spelling for snapshots and exported paths.
        return tree.locate(path).relative_to(tree.root).as_posix()

    def _entry(self, key):
        # Windows OrdinalIgnoreCase only changes case; it does not expand ß to ss.
        return self._entries.get(normcase(key))

    def _validate(self, tree, key, entry):
        if tree.snapshot(key) != entry["before"]:
            raise UserError(STALE + " 草稿与磁盘文件冲突，请放弃草稿后重新开始。")

    def _load(self, tree, path):
        key = self._locate(tree, path)
        entry = self._entry(key)
        if entry is None:
            before = tree.snapshot(key)
            entry = {"key": key, "before": before, "after": before}
            # Do not retain a baseline until an actual modification succeeds.
        else:
            self._validate(tree, key, entry)
        return key, entry

    def _candidate(self, entry, new):
        before, after = entry["before"], new
        if before is None and after is None:
            return None
        if before is not None and before is not True and after == before:
            return None
        return {"key": entry["key"], "before": before, "after": after}

    def _check_capacity(self, key, candidate):
        entries = dict(self._entries)
        folded = normcase(key)
        entries.pop(folded, None)
        if candidate is not None:
            entries[folded] = candidate
        if len(entries) > MAX_FILES:
            raise UserError("每份草稿最多包含 32 个有差异的文件。")
        total = sum(len(item["after"].encode("utf-8")) for item in entries.values())
        if total > MAX_BYTES:
            raise UserError("草稿修改后的文本合计不能超过 2 MiB。")
        return entries

    def read_text(self, path):
        self._active()
        with self._tree() as tree:
            _, entry = self._load(tree, path)
            text = entry["after"]
        if not isinstance(text, str):
            raise UserError("请选择现有文本文件。")
        return text

    def write_text(self, path, text):
        self._active()
        if not isinstance(text, str):
            raise UserError("文本必须是字符串。")
        with self._tree() as tree:
            key, entry = self._load(tree, path)
            # New files retain proposal's target rules. Existing files compare with
            # the draft below, so reverting to the on-disk text is still meaningful.
            if entry["after"] is None:
                proposal(tree, "write_text", {"path": key, "text": text})
            elif not isinstance(entry["after"], str):
                raise UserError("请选择现有的 UTF-8 文本文件。")
            if "\x00" in text or len(text.encode("utf-8")) > LIMIT:
                raise UserError("只支持不超过 256 KiB 的 UTF-8 文本。")
            if text == entry["after"]:
                raise UserError("内容没有变化。")
            candidate = self._candidate(entry, text)
            entries = self._check_capacity(key, candidate)
        self._entries = entries
        self.revision += 1

    def edit_text(self, path, find, replacement):
        self._active()
        if not isinstance(find, str) or not isinstance(replacement, str):
            raise UserError("查找和替换内容必须是字符串。")
        with self._tree() as tree:
            key, entry = self._load(tree, path)
            self._validate(tree, key, entry)
            current = entry["after"]
            if not isinstance(current, str):
                raise UserError("请选择现有的 UTF-8 文本文件。")
            if current.count(find) != 1:
                raise UserError("请提供只匹配一次的原文。")
            if find == replacement:
                raise UserError("内容没有变化。")
            text = current.replace(find, replacement, 1)
            if "\x00" in text:
                raise UserError("只支持不超过 256 KiB 的 UTF-8 文本。")
            # The candidate is the initial-to-final change, not a sequence of edits.
            candidate = self._candidate(entry, text)
            if candidate is None:
                new = entry["before"]
            else:
                new = candidate["after"]
            entries = self._check_capacity(key, candidate)
            # Validate the final UTF-8 size without comparing against the draft.
            if len(new.encode("utf-8")) > LIMIT:
                raise UserError("只支持不超过 256 KiB 的 UTF-8 文本。")
        self._entries = entries
        self.revision += 1

    def fork(self):
        self._active()
        return deepcopy(self)

    def apply_batch(self, operations):
        self._active()
        for item in operations:
            if item["op"] == "edit_text":
                self.edit_text(item["path"], item["find"], item["replacement"])
            else:
                self.write_text(item["path"], item["text"])

    def changes(self):
        self._active()
        with self._tree() as tree:
            for entry in self._entries.values():
                self._locate(tree, entry["key"])
                self._validate(tree, entry["key"], entry)
        return deepcopy(
            {
                entry["key"]: {"before": entry["before"], "after": entry["after"]}
                for entry in self._entries.values()
            }
        )

    def discard(self):
        self._entries = {}
        self._discarded = True
