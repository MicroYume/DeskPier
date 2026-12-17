"""Bounded, metadata-only recursive discovery for an entered workspace Tree."""

import os
import re
from contextlib import ExitStack

from ..config import UserError
from .storage import Tree, handle, parts

if os.name == "nt":
    import pywintypes
    import win32file as win

SCAN_LIMIT = 2000
KINDS = {"all", "file", "directory", "log", "project"}
PROJECT_NAMES = {
    "build.gradle",
    "build.gradle.kts",
    "cargo.toml",
    "cmakelists.txt",
    "composer.json",
    "gemfile",
    "go.mod",
    "go.work",
    "makefile",
    "mix.exs",
    "package.json",
    "package.swift",
    "pipfile",
    "pom.xml",
    "pubspec.yaml",
    "pyproject.toml",
    "requirements.txt",
    "setup.cfg",
    "setup.py",
}
PROJECT_SUFFIXES = (".csproj", ".fsproj", ".sln", ".vbproj")
LOG_NAME = re.compile(r"(?i)\.log(?:\.\d+)?$")
SKIPPED = (UserError, OSError, *((pywintypes.error,) if os.name == "nt" else ()))


def describe(tree, candidate, *, live=False):
    if not live:
        return tree.describe(candidate)
    with handle(candidate, live=True) as item:
        data = {
            "path": candidate.relative_to(tree.root).as_posix(),
            "type": "directory" if item[1] else "file",
            "bytes": 0 if item[1] else item[2],
        }
        if not item[1]:
            info = win.GetFileInformationByHandle(item[0])
            data["bytes"] = info[5] * 2**32 + info[6]
            data["modified"] = info[3].timestamp()
        return data


def find_files(tree: Tree, args: dict):
    """Return relative paths discovered below a directory without reading file contents."""
    if not isinstance(args, dict) or not args.keys() <= {"path", "query", "kind", "limit"}:
        raise UserError("请核对发现参数。")
    path = args.get("path", ".")
    query = args.get("query", "")
    kind = args.get("kind", "all")
    limit = args.get("limit", 40)
    if (
        not isinstance(path, str)
        or not isinstance(query, str)
        or len(query) > 128
        or not isinstance(kind, str)
        or kind not in KINDS
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise UserError("请核对发现参数。")

    base = tree.locate(path, folder=True)
    keyword = query.casefold()
    matches = []
    folders = [base]
    scanned = 0
    truncated = False
    stop = False
    while folders and not stop:
        folder = folders.pop()
        with ExitStack() as pins:
            saved = tree.stack
            tree.stack = pins
            try:
                checked = tree.locate(folder.relative_to(tree.root).as_posix(), folder=True)
                with os.scandir(checked) as entries:
                    for entry in entries:
                        if scanned >= SCAN_LIMIT:
                            truncated = stop = True
                            break
                        scanned += 1
                        candidate = folder / entry.name
                        relative = candidate.relative_to(tree.root).as_posix()
                        if len(relative) > 2048 or len(candidate.relative_to(tree.root).parts) > 48:
                            truncated = True
                            continue
                        try:
                            fields = parts(relative)
                            tree.check(fields)
                            log = bool(LOG_NAME.search(entry.name))
                            data = describe(tree, candidate, live=log)
                        except SKIPPED:
                            continue
                        is_file = data["type"] == "file"
                        if not is_file:
                            folders.append(candidate)
                        name = entry.name.casefold()
                        project = is_file and (
                            name in PROJECT_NAMES or name.endswith(PROJECT_SUFFIXES)
                        )
                        selected = (
                            kind == "all"
                            or kind == data["type"]
                            or (kind == "project" and project)
                            or (kind == "log" and is_file and log)
                        )
                        if selected and keyword in relative.casefold():
                            if kind == "project":
                                data["project_root"] = relative.rpartition("/")[0] or "."
                            matches.append(data)
            except SKIPPED:
                truncated = True
            finally:
                tree.stack = saved

    if kind == "log":
        matches.sort(key=lambda item: (-item["modified"], item["path"].casefold(), item["path"]))
    else:
        matches.sort(key=lambda item: (item["path"].casefold(), item["path"]))
    truncated = truncated or len(matches) > limit
    return {"items": matches[:limit], "truncated": truncated, "scanned": scanned}
