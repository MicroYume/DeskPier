"""Fixed, approved Windows PowerShell metadata check for common development tools."""

import os
import re
import subprocess
import threading
from contextlib import ExitStack
from pathlib import Path

from ..config import UserError
from .storage import handle

if os.name == "nt":
    import pywintypes
    import win32file as win

SYSTEM_ROOT = Path(os.environ.get("SystemRoot", r"C:\Windows"))
SYSTEM32 = SYSTEM_ROOT / "System32"
POWERSHELL = str(SYSTEM32 / "WindowsPowerShell" / "v1.0" / "powershell.exe")
TOOLS = {
    "python": "python.exe",
    "node": "node.exe",
    "npm": "npm.cmd",
    "git": "git.exe",
    "pwsh": "pwsh.exe",
    "uv": "uv.exe",
}
PATH_LIMIT = 64
PATH_INPUT_LIMIT = 256
PATH_CHARACTER_LIMIT = 32767
PATH_DEPTH = 48
PROBE_LIMIT = PATH_LIMIT * len(TOOLS)
HANDLE_LIMIT = 1024
CANDIDATE_ENV_LIMIT = 16000
ENVIRONMENT_LIMIT = 30000
TIMEOUT = 10
ERROR = "无法完成开发工具可用性检查。"
SKIPPED = (UserError, OSError, ValueError, *((pywintypes.error,) if os.name == "nt" else ()))
SCRIPT = (
    "$ErrorActionPreference='Stop';"
    "$names=@('python','node','npm','git','pwsh','uv');"
    "$candidates=@($env:GATEWAY_TOOLCHECK_CANDIDATES -split ';' | Where-Object {$_});"
    "foreach($name in $names){$found=$false;$prefix=$name+'|';"
    "foreach($item in $candidates){"
    "if($item.StartsWith($prefix,[System.StringComparison]::Ordinal)){"
    "$candidate=$item.Substring($prefix.Length);"
    "if([IO.File]::Exists($candidate)){$found=$true;break}}};"
    "[Console]::Out.WriteLine($name+'='+$found.ToString().ToLowerInvariant())}"
)


class _Skip(Exception):
    pass


class _Stop(Exception):
    pass


def _command():
    return [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", SCRIPT]


def preview():
    """Return the exact fixed command shown for local approval, without executing it."""
    return subprocess.list2cmdline(_command())


def _paths():
    raw_path = os.environ.get("PATH", "")
    if len(raw_path) > PATH_CHARACTER_LIMIT:
        return []
    directories = []
    seen = set()
    for raw in raw_path.split(os.pathsep)[:PATH_INPUT_LIMIT]:
        if len(directories) >= PATH_LIMIT:
            break
        if (
            len(raw) > 2048
            or not re.match(r"^[a-zA-Z]:[\\/]", raw)
            or ".." in re.split(r"[\\/]", raw)
        ):
            continue
        try:
            path = Path(raw)
            if (
                len(str(path)) > 2048
                or len(path.parts) - 1 > PATH_DEPTH
                or win.GetDriveType(path.anchor) != 3
            ):
                continue
            key = str(path)
            if key not in seen:
                seen.add(key)
                directories.append(path)
        except SKIPPED:
            continue
    return directories


def _pin(stack, cache, path, *, directory):
    chain = []
    current = Path(path.anchor)
    chain.append(current)
    for name in path.parts[1:]:
        current = current / name
        chain.append(current)
    item = None
    for index, current in enumerate(chain):
        key = str(current)
        if key not in cache:
            if len(cache) >= HANDLE_LIMIT:
                raise _Stop()
            # Read access pins names against Windows POSIX delete/rename; no file bytes are read.
            cache[key] = stack.enter_context(handle(current, read=True, ancestor=True))
        item = cache[key]
        if index < len(chain) - 1 and not item[1]:
            raise _Skip()
    if item is None or item[1] != directory:
        raise _Skip()


def _candidates(stack):
    cache = {}
    candidates = []
    size = 0
    probes = 0
    for folder in _paths():
        try:
            _pin(stack, cache, folder, directory=True)
            for name, filename in TOOLS.items():
                if probes >= PROBE_LIMIT:
                    return candidates
                probes += 1
                candidate = folder / filename
                try:
                    _pin(stack, cache, candidate, directory=False)
                except _Skip:
                    continue
                except SKIPPED:
                    continue
                pair = f"{name}|{candidate}"
                addition = len(pair) + (1 if candidates else 0)
                if size + addition > CANDIDATE_ENV_LIMIT:
                    return candidates
                candidates.append(pair)
                size += addition
        except _Stop:
            return candidates
        except _Skip:
            continue
        except SKIPPED:
            continue
    return candidates


def _environment(candidates):
    result = {
        "SystemRoot": str(SYSTEM_ROOT),
        "WINDIR": str(SYSTEM_ROOT),
        "COMSPEC": str(SYSTEM32 / "cmd.exe"),
        "PATH": str(SYSTEM32),
        "PSModulePath": str(SYSTEM32 / "WindowsPowerShell" / "v1.0" / "Modules"),
        "GATEWAY_TOOLCHECK_CANDIDATES": os.pathsep.join(candidates),
    }
    if sum(len(key) + len(value) + 2 for key, value in result.items()) > ENVIRONMENT_LIMIT:
        raise ValueError("Tool check environment is too large")
    return result


def _parse(output):
    if not isinstance(output, str):
        raise ValueError("Invalid tool check output")
    values = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        name, separator, value = line.strip().partition("=")
        if separator != "=" or name not in TOOLS or name in values or value not in ("true", "false"):
            raise ValueError("Unexpected tool check output")
        values[name] = value == "true"
    if values.keys() != TOOLS.keys():
        raise ValueError("Incomplete tool check output")
    return {"tools": {name: values[name] for name in TOOLS}}


def check_tools():
    """Check only fixed file names in bounded local-fixed-disk PATH directories."""
    if os.name != "nt":
        raise UserError(ERROR)
    try:
        with ExitStack() as stack:
            env = _environment(_candidates(stack))
            if os.environ.get("DESKPIER_MCP_ENGINE") == "go":
                from . import go_job

                # Keep all path handles pinned until the job has exited. The
                # capture is private to this parser, never a shell result.
                result = go_job.run(SYSTEM32, threading.Event(), _command(), env, TIMEOUT, True)
                if result["status"] != "completed" or result["exit_code"] != 0 or result["truncated"]:
                    raise ValueError("Tool check failed")
                return _parse(result["output"])
            completed = subprocess.run(
                _command(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=TIMEOUT,
                cwd=str(SYSTEM32),
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
                shell=False,
            )
            if completed.returncode != 0:
                raise ValueError("Tool check failed")
            return _parse(completed.stdout)
    except (OSError, RuntimeError, subprocess.SubprocessError, UserError, ValueError):
        raise UserError(ERROR) from None
