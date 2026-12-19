"""Assemble a Windows x64 ZIP from explicit source files and SHA-256 pinned archives."""

import hashlib
import io
import json
import re
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
CACHE = ROOT / ".tmp" / "portable"
LOCK = ROOT / "tools" / "windows-runtime.lock"
PRODUCT_NAME = "DeskPier"


def release_version():
    source = (ROOT / "gateway/runtime.py").read_text("utf-8")
    return re.search(r'^SERVER_VERSION = "([a-z0-9.-]+)"$', source, re.MULTILINE)[1]


def archive_name(kind):
    return f"{PRODUCT_NAME}-{release_version()}-{kind}.zip"


SOURCES = (
    "gateway/__init__.py",
    "gateway/workspace/__init__.py",
    "gateway/workspace/agent.py",
    "gateway/workspace/discovery.py",
    "gateway/workspace/inspection.py",
    "gateway/workspace/testjob.py",
    "gateway/workspace/terminal.py",
    "gateway/workspace/command_log.py",
    "gateway/workspace/image.py",
    "gateway/workspace/screen.py",
    "gateway/workspace/vision_probe.py",
    "gateway/workspace/ocr.py",
    "gateway/workspace/running.py",
    "gateway/workspace/toolcheck.py",
    "gateway/workspace/desktop.py",
    "gateway/workspace/draft.py",
    "gateway/workspace/history.py",
    "gateway/workspace/storage.py",
    "gateway/adapters.py",
    "gateway/config.py",
    "gateway/control.py",
    "gateway/course_link.py",
    "gateway/demo.py",
    "gateway/funnel.py",
    "gateway/http.py",
    "gateway/oauth.py",
    "gateway/runtime.py",
    "gateway/tool_calls.py",
    "gateway/skills.py",
    "gateway/fixed.py",
    "gateway/address_record.py",
    "gateway/address_route.py",
    "gateway/addresses.py",
    "gateway/library.py",
    "web/build/overview.js",
    "gateway/server.py",
    "gateway/tray.py",
    "gateway/tunnel.py",
    "gateway/static/gateway.ico",
    "gateway/static/index.html",
    "gateway/static/style.css",
    "gateway/static/app.js",
    "gateway/static/capture.js",
    "extension/manifest.json",
    "extension/worker.js",
    "servers.example.json",
)
COMMANDS = {
    "启动网关.bat": "gateway.control open",
    "打开面板.bat": "gateway.control open",
    "停止网关.bat": "gateway.control stop",
    "临时公网联调.bat": "gateway.funnel",
}
PYTHON = "python-3.14.11-embed-amd64.zip"
PTH = "python314.zip\n.\nLib/site-packages\nLib/site-packages/win32\nLib/site-packages/win32/lib\n..\n"
# Only the extensions needed for DPAPI, the tray and Windows process management.
WIN32 = {
    "win32/_win32sysloader.pyd",
    "win32/win32api.pyd",
    "win32/win32file.pyd",
    "win32/win32event.pyd",
    "win32/win32process.pyd",
    "win32/lib/win32timezone.py",
    "win32/win32gui.pyd",
    "win32/win32crypt.pyd",
    "win32/win32job.pyd",
    "win32/lib/pywintypes.py",
    "win32/lib/win32con.py",
    "pywin32_system32/pywintypes314.dll",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def dependencies():
    expected = {
        line.lower().replace("-", "_")
        for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line
    }
    expected.add(PYTHON)
    for line in LOCK.read_text("utf-8-sig").splitlines():
        checksum, url = line.split()
        parts = urlsplit(url)
        name = PurePosixPath(parts.path).name
        if parts.scheme != "https" or not re.fullmatch(r"[A-Za-z0-9._+-]+", name):
            raise ValueError("Invalid artifact URL")
        if name == PYTHON and parts.hostname == "www.python.org":
            expected.remove(name)
            path = CACHE / name
        elif name.endswith(".whl") and parts.hostname == "files.pythonhosted.org":
            package, version, _ = name.split("-", 2)
            expected.remove(f"{package.lower()}=={version}")
            path = CACHE / "wheels" / name
        else:
            raise ValueError(f"Unexpected artifact {name}")
        if path.is_file():
            data = path.read_bytes()
        else:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read()
        if sha(data) != checksum:
            raise ValueError(f"SHA-256 mismatch for {name}")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        yield name, data
    if expected:
        raise ValueError(f"Missing artifacts {sorted(expected)}")


def launcher(command):
    text = f"""@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
if not exist "runtime\\python.exe" (
  echo 请先将整个 ZIP 解压到本机文件夹。
  pause
  exit /b 1
)
"runtime\\python.exe" -X utf8 -m {command}
if errorlevel 1 (
  pause
  exit /b 1
)
"""
    return text.replace("\n", "\r\n").encode()


def runtime_files():
    for name, data in dependencies():
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            python = name == PYTHON
            pywin = name.startswith("pywin32-")
            if pywin and not WIN32.issubset(archive.namelist()):
                raise ValueError("Incomplete pywin32 runtime")
            if not any("license" in n.lower() or "copying" in n.lower() for n in archive.namelist()):
                raise ValueError(f"Missing license in {name}")
            for info in archive.infolist():
                n = info.filename
                if info.is_dir() or (pywin and n not in WIN32 and ".dist-info/" not in n):
                    continue
                if python:
                    yield "runtime/" + n, PTH.encode() if n == "python314._pth" else archive.read(info)
                elif n == "pywin32_system32/pywintypes314.dll":
                    yield "runtime/pywintypes314.dll", archive.read(info)
                else:
                    yield "runtime/Lib/site-packages/" + n, archive.read(info)


def files():
    for path in SOURCES:
        data = (ROOT / path).read_bytes()
        if path == "servers.example.json":
            config = json.loads(data)
            if config != {
                "servers": {
                    "demo": {
                        "title": "模拟服务",
                        "command": "{python}",
                        "args": ["-m", "gateway.demo"],
                        "enabled": True,
                        "allowed_tools": ["get_courses", "get_todos"],
                    }
                }
            }:
                raise ValueError("Expected an offline demo-only configuration")
        yield path, data
    yield "使用说明.txt", (ROOT / "docs" / "便携版使用说明.txt").read_bytes()
    yield (
        "第三方组件.txt",
        ("CPython 3.14.11 (Windows x64)\n" + (ROOT / "requirements.txt").read_text()).encode(),
    )
    for name, command in COMMANDS.items():
        yield name, launcher(command)
    yield from runtime_files()


def build():
    DIST.mkdir(exist_ok=True)
    target = DIST / archive_name("windows-x64")
    names = set()
    with tempfile.TemporaryDirectory(dir=DIST) as tmp:
        stage = Path(tmp) / target.name
        with zipfile.ZipFile(stage, "w") as out:
            for path, data in files():
                if (
                    path.lower() in names
                    or path.startswith("/")
                    or ".." in path.split("/")
                    or "\\" in path
                    or ":" in path
                    or set(path.split("/")) & {".state", "servers.json", ".venv", "__pycache__"}
                ):
                    raise ValueError(f"Unsafe or duplicate entry {path}")
                names.add(path.lower())
                if not path.startswith("runtime/") and re.search(
                    rb"(?i)(?:[A-Z]:[\\/]Users[\\/]|[A-Z]:[\\/]Agent[\\/]|[A-Z]:[\\/]Environment[\\/]|https://[a-z0-9.-]+\.ts\.net|BEGIN .*PRIVATE KEY)",
                    data,
                ):
                    raise ValueError(f"Check personal data in {path}")
                info = zipfile.ZipInfo(PRODUCT_NAME + "/" + path)
                info.create_system = 0
                out.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
        checksum = sha(stage.read_bytes())
        stage.replace(target)
        target.with_suffix(".zip.sha256").write_text(f"{checksum}  {target.name}\n", "ascii")
    print(f"{target.name} ({len(names)} entries, {target.stat().st_size:,} bytes)\n{checksum}")
    return target


if __name__ == "__main__":
    build()
