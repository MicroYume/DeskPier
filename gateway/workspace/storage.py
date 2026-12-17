"""Windows workspaces. Traverse one component at a time and hold parents open during use."""

import fnmatch
import os
import re
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..config import ROOT, UserError

if os.name == "nt":
    import msvcrt
    import pywintypes
    import win32file as win

LIMIT = 256 * 1024
DENIED = "路径不可用。请使用工作区内未被忽略的普通文件或目录。"
STALE = "目录或文件已变化。请重新读取后再提交。"


class ApplyError(UserError):
    """A group write failed and some already-written paths could not be restored."""

    def __init__(self, paths, *, unknown=()):
        self.unrecovered = tuple(paths)
        self.unknown = tuple(unknown)
        super().__init__("操作失败，以下路径未能安全恢复：" + "、".join(self.unrecovered))


ANY_IDENTITY = object()
# Skip private settings even when a workspace has no ignore file.
PRIVATE = {
    ".git",
    ".hg",
    ".svn",
    ".ssh",
    ".aws",
    ".gnupg",
    ".azure",
    ".kube",
    ".codex",
    ".gemini",
    ".config",
    ".claude",
    ".docker",
    ".git-credentials",
    ".state",
    ".mcpignore",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".venv",
    "node_modules",
    "__pycache__",
    "id_rsa",
    "id_ed25519",
    "servers.json",
    "servers.json.tmp",
    "credentials.json",
    "desktop.ini",
    "ntuser.dat",
}
BAD_NAME = re.compile(r'[<>:"|?*\x00-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069]')
DEVICE = re.compile(r"(?i)(?:con|aux|prn|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])(?: *\.|$)")


def component(name):
    if (
        not name
        or len(name) > 255
        or name.endswith((" ", "."))
        or BAD_NAME.search(name)
        or DEVICE.match(name)
        or "/" in name
        or "\\" in name
    ):
        raise UserError(DENIED)


def parts(path):
    if path == ".":
        return ()
    if not isinstance(path, str) or len(path) > 2048:
        raise UserError(DENIED)
    fields = path.replace("\\", "/").split("/")
    if len(fields) > 48:
        raise UserError(DENIED)
    for name in fields:
        component(name)
    return tuple(fields)


def root_path(value):
    if os.name != "nt":
        raise UserError("工作区需要 Windows。")
    if not isinstance(value, str) or not re.match(r"^[a-zA-Z]:[/\\]", value) or len(value) > 2048:
        raise UserError("请选择本机固定磁盘上的文件夹，或填写完整路径。")
    path = Path(value)
    for name in path.parts[1:]:
        component(name)
    if not path.name or win.GetDriveType(path.anchor) != 3:
        raise UserError("请指定本机固定磁盘内的一个子目录。")
    home = Path.home()
    if (
        home.is_relative_to(path)
        or ROOT.is_relative_to(path)
        or path.is_relative_to(ROOT)
        or any(
            path.is_relative_to(Path(os.environ[k]))
            for k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)")
            if k in os.environ
        )
        or any(s.casefold() in PRIVATE or s.casefold().startswith(".env") for s in path.parts)
        or path.name.casefold() == "appdata"
    ):
        raise UserError("请另选独立的项目文件夹，避开用户主目录、系统目录、私密目录和网关安装目录。")
    return path


@contextmanager
def handle(path, *, read=False, optional=False, ancestor=False):
    # OPEN_REPARSE_POINT and BACKUP_SEMANTICS. Never request a write or delete share.
    try:
        h = win.CreateFile(str(path), 0x80000000 if read else 0x80, 1, None, 3, 0x02200000, None)
    except pywintypes.error as exc:
        if optional and exc.winerror == 2:
            yield None
            return
        raise UserError(DENIED) from None
    try:
        info = win.GetFileInformationByHandle(h)
        flags = info[0]
        is_dir = bool(flags & stat.FILE_ATTRIBUTE_DIRECTORY)
        if (
            flags & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not is_dir and info[7] != 1)
            or (not ancestor and flags & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM))
        ):
            raise UserError(DENIED)
        real = win.GetFinalPathNameByHandle(h, 0)
        if real.lower() != ("\\\\?\\" + str(path)).lower():
            raise UserError(DENIED)
        yield h, is_dir, info[5] * 2**32 + info[6], f"{info[4]}-{info[8]}-{info[9]}"
    finally:
        h.Close()


def load_text(item, limit=LIMIT):
    if item[1] or item[2] > limit:
        raise UserError("只支持不超过 256 KiB 的 UTF-8 文本。")
    raw = win.ReadFile(item[0], limit + 1)[1]
    if len(raw) > limit or b"\x00" in raw:
        raise UserError("只支持 UTF-8 文本。")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise UserError("只支持 UTF-8 文本。") from None
def descriptor_identity(file):
    info = win.GetFileInformationByHandle(msvcrt.get_osfhandle(file.fileno()))
    return f"{info[4]}-{info[8]}-{info[9]}"


class Tree:
    """A single operation. File contents and ignore rules never survive in a global cache."""

    def __init__(self, value, identity=None):
        self.root = root_path(value)
        self.identity = identity
        self.stack = ExitStack()
        self.rules = []

    def __enter__(self):
        try:
            for p in [*reversed(self.root.parents), self.root]:
                if p.name:
                    item = self.stack.enter_context(handle(p, ancestor=True))
                    if not item[1]:
                        raise UserError(DENIED)
            if self.identity and self.identity != item[3]:
                raise UserError("工作区目录已更换，请移除工作区后重新添加。")
            self.identity = item[3]
            try:
                ignore = self.stack.enter_context(
                    handle(self.root / ".mcpignore", read=True, optional=True, ancestor=True)
                )
                if ignore:
                    lines = load_text(ignore, 16384).lstrip("\ufeff").splitlines()
                    for line in lines:
                        rule = line.strip().casefold().replace("\\", "/").strip("/")
                        if rule and not rule.startswith("#"):
                            if len(rule) > 256 or len(self.rules) >= 128 or rule.startswith("!"):
                                raise UserError(DENIED)
                            self.rules.append(rule)
            except UserError:
                raise UserError("请检查根目录的 .mcpignore 文件，需为 UTF-8 文本且不含反向规则。") from None
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args):
        self.stack.close()

    def check(self, fields):
        name = fields[-1].casefold()
        relative = "/".join(fields).casefold()
        if (
            name in PRIVATE
            or name == "appdata"
            or name.startswith((".env", ".gateway-tmp-", "id_ecdsa", "id_ed25519", "id_rsa"))
            or name.endswith((".key", ".pem", ".pfx", ".p12", ".kdbx"))
            or any(fnmatch.fnmatchcase(relative if "/" in rule else name, rule) for rule in self.rules)
        ):
            raise UserError(DENIED)

    def locate(self, relative, *, folder=False):
        names = parts(relative)
        if not names and not folder:
            raise UserError(DENIED)
        p = self.root
        for index, name in enumerate(names):
            self.check(names[: index + 1])
            p = p / name
            if (folder or index + 1 < len(names)) and not self.stack.enter_context(handle(p))[1]:
                raise UserError(DENIED)
        return p

    def snapshot(self, relative):
        path = self.locate(relative)
        with handle(path, read=True, optional=True) as item:
            if item is None:
                return None
            return True if item[1] else load_text(item)

    def file_identity(self, relative):
        path = self.locate(relative)
        with handle(path, optional=True) as item:
            return item[3] if item else None

    def describe(self, path):
        with handle(path) as item:
            return {
                "path": path.relative_to(self.root).as_posix(),
                "type": "directory" if item[1] else "file",
                "bytes": 0 if item[1] else item[2],
            }

    def query(self, op, args):
        rel = args.get("path", ".")
        if op == "read_text":
            text = self.snapshot(rel)
            if not isinstance(text, str):
                raise UserError("请选择现有文本文件。")
            return {"text": text}
        if op == "stat_path":
            return self.describe(self.root if rel == "." else self.locate(rel))
        base = self.locate(rel, folder=True)
        search = op == "search_text"
        keyword = args.get("query", "").casefold()
        result = []
        folders = [base]
        count = total = 0
        while folders:
            folder = folders.pop()
            with ExitStack() as pins:
                saved = self.stack
                self.stack = pins
                try:
                    checked = self.locate(folder.relative_to(self.root).as_posix(), folder=True)
                    with os.scandir(checked) as files:
                        for f in files:
                            count += 1
                            if count > 2000 or len(result) >= 200:
                                return {"items": result, "truncated": True}
                            p = folder / f.name
                            try:
                                component(f.name)
                                self.check(p.relative_to(self.root).parts)
                                data = self.describe(p)
                                if not search:
                                    result.append(data)
                                elif data["type"] == "directory":
                                    if len(p.relative_to(self.root).parts) <= 48:
                                        folders.append(p)
                                elif data["bytes"] <= LIMIT:
                                    with handle(p, read=True) as item:
                                        total += item[2]
                                        if total > 8 * 1024**2:
                                            return {"items": result, "truncated": True}
                                        text = load_text(item)
                                    for n, line in enumerate(text.splitlines(), 1):
                                        at = line.casefold().find(keyword)
                                        if at >= 0:
                                            result.append(
                                                {
                                                    "path": data["path"],
                                                    "line": n,
                                                    "text": line[max(at - 70, 0) : at + 180],
                                                }
                                            )
                                            if len(result) >= 100:
                                                return {"items": result, "truncated": True}
                            except (UserError, OSError, pywintypes.error):
                                continue
                finally:
                    self.stack = saved
        return {"items": result, "truncated": False}

    def check_group(self, before, after):
        if not before or before.keys() != after.keys():
            raise UserError("整组修改的路径和内容不完整。")
        paths = {key: self.locate(key) for key in before}
        if any(self.snapshot(key) != old for key, old in before.items()):
            raise UserError(STALE)
        return paths

    def _check_write(self, name, old):
        if self.snapshot(name) != old:
            raise UserError(STALE)
        expected = getattr(self, "_expected_identity", ANY_IDENTITY)
        if expected is not ANY_IDENTITY and self.file_identity(name) != expected:
            raise UserError(STALE + " 文件身份已变化。")

    def _write_with_identity(self, name, old, new, expected):
        previous = getattr(self, "_expected_identity", ANY_IDENTITY)
        self._expected_identity = expected
        try:
            return self._write(name, old, new)
        finally:
            self._expected_identity = previous

    def _verify_write_handle(self, name, path, old):
        """Recheck content and identity on one handle immediately before a single path operation."""
        expected = getattr(self, "_expected_identity", ANY_IDENTITY)
        with handle(path, read=True, optional=True) as item:
            if item is None:
                actual, actual_id = None, None
            else:
                actual = True if item[1] else load_text(item)
                actual_id = item[3]
        if actual != old:
            raise UserError(STALE)
        if expected is not ANY_IDENTITY and actual_id != expected:
            raise UserError(STALE + " 文件身份已变化。")

    def _write(self, name, old, new):
        path = self.locate(name)
        self._check_write(name, old)
        written = None
        if new is True:
            path.mkdir()
        elif new is None:
            if old is True:
                path.rmdir()  # empty folders only
            else:
                self._check_write(name, old)
                self._verify_write_handle(name, path, old)
                # Closing the handle cannot eliminate the OS race before this single unlink.
                path.unlink()
        else:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gateway-tmp-")
            try:
                with os.fdopen(fd, "wb") as target:
                    target.write(new.encode("utf-8"))
                    target.flush()
                    os.fsync(target.fileno())
                    written = descriptor_identity(target)
                self._check_write(name, old)
                if old is None:
                    os.rename(tmp, path)  # Windows refuses an existing destination
                else:
                    self._verify_write_handle(name, path, old)
                    # Keep ordinary writes atomic: one replace, no move-aside window or backup cleanup.
                    os.replace(tmp, path)
                tmp = None
            finally:
                if tmp is not None:
                    Path(tmp).unlink(missing_ok=True)
        return written

    def rollback(self, before, after, applied, progress=None, identities=None):
        failed = []
        for name in reversed(list(applied)):
            try:
                after_id = identities[name] if identities is not None else self.file_identity(name)
            except Exception as exc:
                raise ApplyError([name], unknown=[name]) from exc
            try:
                if progress:
                    progress(name, "restoring")
                self._write_with_identity(name, after[name], before[name], after_id)
            except Exception as exc:
                try:
                    unchanged = self.file_identity(name) == after_id
                    if progress:
                        progress(name, "applied" if unchanged else "restoring")
                except Exception as progress_error:
                    raise ApplyError([name], unknown=[name]) from progress_error
                failed.append(name)
                if not unchanged:
                    raise ApplyError(failed, unknown=[name]) from exc
                continue
            if progress:
                try:
                    progress(name, "restored")
                except Exception as exc:
                    raise ApplyError([name], unknown=[name]) from exc
        if failed:
            raise ApplyError(failed)

    def _apply_group(self, before, after, progress=None):
        self.check_group(before, after)
        applied = []
        applied_ids = {}
        for name, old in before.items():
            try:
                before_id = self.file_identity(name)
            except Exception as exc:
                raise ApplyError([name], unknown=[name]) from exc
            try:
                if progress:
                    progress(name, "writing")
            except Exception as exc:
                raise ApplyError([name], unknown=[name]) from exc
            try:
                after_id = self._write_with_identity(name, old, after[name], before_id)
            except Exception as exc:
                try:
                    untouched = self.file_identity(name) == before_id
                    if progress:
                        progress(name, "planned" if untouched else "writing")
                except Exception as progress_error:
                    raise ApplyError([name], unknown=[name]) from progress_error
                if not untouched:
                    raise ApplyError([name], unknown=[name]) from exc
                try:
                    self.rollback(before, after, applied, progress, applied_ids)
                except ApplyError as rollback_error:
                    raise rollback_error from exc
                raise
            applied.append(name)
            applied_ids[name] = after_id
            try:
                if progress:
                    progress(name, "applied", after_id)
            except Exception as exc:
                raise ApplyError([name], unknown=[name]) from exc
        return applied

    def apply(self, before, after, *, group=False, progress=None):
        if group:
            return self._apply_group(before, after, progress)
        paths = {key: self.locate(key) for key in before}
        if any(self.snapshot(key) != old for key, old in before.items()):
            raise UserError(STALE)
        if len(paths) == 2:
            src, dst = paths
            if before[src] is None:
                src, dst = dst, src
            paths[src].rename(paths[dst])
            return
        name = next(iter(paths))
        old, new = before[name], after[name]
        self._write(name, old, new)
