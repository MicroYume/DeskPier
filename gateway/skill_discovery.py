"""Explicit local-only discovery. Scan tickets remember paths and hashes, never file bodies."""
import asyncio
import os
import re
import secrets
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .config import UserError
from .skill_packages import Package, FILE_LIMIT, FILE_COUNT, PACKAGE_LIMIT, ignored, supported
from .workspace import storage

EXPIRED = '扫描结果已过期或文件有变化，请重新扫描。'
INVALID = '请选择本机固定磁盘上的 Skill 目录或它的上一级目录。'
SCAN_TTL = 300
MAX_ITEMS = 200
MAX_ENTRIES = 12000
MAX_BYTES = 48 * 1024 * 1024
LIBRARY_LIMIT = 32 * 1024 * 1024  # encoded snapshots in settings


def roots():
    home = Path.home()
    return [
        ('Codex', Path(os.environ.get('CODEX_HOME') or home / '.codex') / 'skills'),
        ('Agents', home / '.agents/skills'),
        ('Claude Code', Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude') / 'skills'),
        ('Gemini', home / '.gemini/skills'),
        ('Antigravity', home / '.gemini/antigravity/skills'),
        ('OpenCode', Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config') / 'opencode/skills'),
        ('CC Switch', home / '.cc-switch/skills'),
        ('Cursor', home / '.cursor/skills'),
        ('Kimi', home / '.kimi/skills'),
    ]


def local_path(value):
    if (os.name != 'nt' or not isinstance(value, str) or len(value) > 2048
            or not re.match(r'^[a-zA-Z]:[/\\]', value)):
        raise UserError(INVALID)
    path = Path(value)
    if not path.name or storage.win.GetDriveType(path.anchor) != 3:
        raise UserError(INVALID)
    for name in path.parts[1:]:
        storage.component(name)
    return path


@contextmanager
def pinned(root):
    with ExitStack() as stack:
        for parent in [*reversed(root.parents), root]:
            if parent.name and not stack.enter_context(storage.handle(parent, ancestor=True))[1]:
                raise UserError(INVALID)
        yield


class BudgetExceeded(Exception):
    pass


@dataclass
class Budget:
    entries: int = 0
    size: int = 0

    def children(self, folder):
        with os.scandir(folder) as items:
            for item in items:
                self.entries += 1
                if self.entries > MAX_ENTRIES:
                    raise BudgetExceeded
                if ignored(item.name):
                    continue
                try:
                    storage.component(item.name)
                except UserError:
                    continue  # An unsupported Windows filename must not hide unrelated Skills.
                yield folder / item.name


def collect(root, budget):
    files = {}
    size = 0
    entries = 0

    def visit(folder, depth):
        nonlocal size, entries
        for child in budget.children(folder):
            entries += 1
            if depth > 10 or entries > 512:
                raise ValueError('too many entries')
            with storage.handle(child) as entry:
                if entry[1]:
                    visit(child, depth + 1)
                elif supported(child):
                    size += entry[2]
                    if size > PACKAGE_LIMIT or entry[2] > FILE_LIMIT or len(files) >= FILE_COUNT:
                        raise ValueError('package limit')
                    budget.size += entry[2]
                    if budget.size > MAX_BYTES:
                        raise BudgetExceeded
                    path = child.relative_to(root).as_posix()
                    if path.lower() == 'skill.md':
                        path = 'SKILL.md'
                    with storage.handle(child, read=True) as handle:
                        raw = storage.win.ReadFile(handle[0], entry[2] + 1)[1]
                        if len(raw) != entry[2]:
                            raise ValueError('changed entry')
                        files[path] = raw

    with pinned(root):
        visit(root, 1)
    return Package.validate(files)


def discover(path, installed):
    if os.name != 'nt':
        raise UserError(INVALID)
    import pywintypes
    skip_errors = (OSError, UserError, ValueError, KeyError, pywintypes.error)
    sources = [('自定义目录', local_path(path))] if path is not None else roots()
    items, candidates, seen = [], {}, set()
    budget = Budget()
    skipped, truncated = 0, False

    def inspect(label, folder):
        nonlocal skipped
        if folder in seen:
            return
        seen.add(folder)
        if len(items) >= MAX_ITEMS:
            raise BudgetExceeded
        try:
            with storage.handle(folder, ancestor=True) as handle:
                if not handle[1]:
                    return
                with storage.handle(folder / 'SKILL.md', optional=True) as doc:
                    if not doc or doc[1]:
                        skipped += 1
                        return
                    pkg = collect(folder, budget)
            key = secrets.token_urlsafe(12)
            candidates[key] = (folder, pkg.fingerprint())
            items.append(dict(id=key, name=pkg.name, description=pkg.description, source=label + ' · ' + folder.name,
                              installed=pkg.name in installed, **pkg.index()))
        except skip_errors:
            skipped += 1

    try:
        for source, root in sources:
            try:
                root = local_path(str(root))
                with pinned(root):
                    with storage.handle(root / 'SKILL.md', optional=True) as doc:
                        if doc:
                            inspect(source, root)
                            continue
                    for folder in budget.children(root):
                        inspect(source, folder)
            except skip_errors:
                if path is not None:
                    raise UserError(INVALID) from None
    except BudgetExceeded:
        truncated = True
    return dict(items=sorted(items, key=lambda item: item['name']), skipped=skipped, truncated=truncated), candidates


def seal_selected(selected, used, installed):
    output = {}
    budget = Budget()
    for path, expected in selected:
        try:
            pkg = collect(path, budget)
            if pkg.fingerprint() != expected:
                raise UserError(EXPIRED)
            record = pkg.seal()
        except Exception:
            raise UserError(EXPIRED) from None
        used += len(record['sealed'])
        if used > LIBRARY_LIMIT:
            raise UserError('Skill 库容量不足，请减少选择或移除不用的包。')
        if pkg.name in installed or pkg.name in output:
            raise UserError('不能重复导入同名 Skill。')
        output[pkg.name] = record
    return output


class LocalImports:
    def __init__(self):
        self.ticket = None
        self.expiry_timer = None
        self.busy = False

    def clear(self):
        self.ticket = None
        if self.expiry_timer is not None:
            self.expiry_timer.cancel()
            self.expiry_timer = None

    async def run(self, data, library):
        fields = set(data) - {'action', 'revision'}
        if self.busy:
            raise UserError('本机正在扫描或导入，请稍后再试。')
        self.busy = True
        try:
            rev = data['revision']
            existing = library.settings.skills
            if data['action'] == 'scan-local' and fields in (set(), {'path'}):
                self.clear()
                if 'path' in data and not isinstance(data['path'], str):
                    raise UserError(INVALID)
                result, candidates = await asyncio.to_thread(discover, data.get('path'), set(existing))
                if rev != library.revision:
                    raise UserError(EXPIRED)
                key = secrets.token_urlsafe(24)
                self.ticket = (key, rev, monotonic() + SCAN_TTL, candidates)
                self.expiry_timer = asyncio.get_running_loop().call_later(SCAN_TTL, self.clear)
                return dict(ticket=key, **result)
            if data['action'] != 'import-local' or fields != {'ticket', 'ids'} or not self.ticket:
                raise UserError(EXPIRED)
            key, before, expiry, candidates = self.ticket
            ids = data['ids']
            if rev != before or monotonic() >= expiry:
                self.clear()
                raise UserError(EXPIRED)
            if (data['ticket'] != key or not isinstance(ids, list)
                    or not 1 <= len(ids) <= MAX_ITEMS or not all(isinstance(k, str) and k in candidates for k in ids)
                    or len(ids) != len(set(ids))):
                raise UserError(EXPIRED)
            self.clear()
            used = sum(len(r['sealed']) for r in existing.values())
            records = await asyncio.to_thread(seal_selected, [candidates[k] for k in ids], used, set(existing))
            if rev != library.revision or monotonic() >= expiry:
                raise UserError(EXPIRED)
            return records
        finally:
            self.busy = False
