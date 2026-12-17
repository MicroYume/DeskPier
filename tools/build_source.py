"""Create an independent source snapshot without local setup notes, runtime or user data."""

import re
import tempfile
import zipfile
from pathlib import Path

from build_portable import COMMANDS, DIST, PRODUCT_NAME, ROOT, SOURCES, archive_name, sha

# Include only reviewed source files. In particular, never walk the working directory.
MANIFEST = (
    *SOURCES,
    *COMMANDS,
    "安装依赖.bat",
    ".gitignore",
    "README.md",
    "requirements.txt",
    "docs/本地工作区.md",
    "docs/连续调用测试.md",
    "docs/本地工作区.png",
    "docs/审批预览.png",
    "docs/便携版使用说明.txt",
    "tools/build_portable.py",
    "tools/build_source.py",
    "tools/smoke_portable.py",
    "tools/workspace_chain.py",
    "tools/windows-runtime.lock",
    "tests/test_desktop.py",
    "tests/test_gateway.py",
    "tests/test_workspace.py",
    "tests/test_workspace_discovery.py",
    "tests/test_workspace_inspect.py",
    "tests/test_workspace_jobs.py",
    "tests/test_workspace_image.py",
    "tests/test_workspace_capture.py",
    "tests/test_workspace_terminal.py",
    "tests/test_workspace_wait.py",
    "tests/test_workspace_command_log.py",
    "tests/test_workspace_toolcheck.py",
    "tests/test_workspace_chain.py",
    "tests/test_workspace_draft.py",
    "tests/test_workspace_draft_mcp.py",
    "tests/test_workspace_draft_panel.py",
    "tests/test_workspace_draft_commit.py",
    "tests/fixtures/course_rows.py",
    "tests/fixtures/independent.cjs",
)


def build(output_dir=None):
    destination = Path(output_dir) if output_dir is not None else DIST
    destination.mkdir(exist_ok=True)
    target = destination / archive_name("source")
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        stage = Path(tmp) / target.name
        with zipfile.ZipFile(stage, "w") as out:
            for name in MANIFEST:
                path = ROOT / name
                if (
                    not path.is_relative_to(ROOT)
                    or path.resolve() != path
                    or set(Path(name).parts) & {"servers.json", ".state", ".venv", ".tmp"}
                ):
                    raise ValueError(f"Unexpected source file: {name}")
                data = path.read_bytes()
                if re.search(
                    rb"(?i)(?:[A-Z]:[\\/]Users[\\/]|[A-Z]:[\\/]Agent[\\/]|[A-Z]:[\\/]Environment[\\/]|BEGIN [A-Z ]*PRIVATE KEY)",
                    data,
                ):
                    raise ValueError(f"Check personal data in {name}")
                for host in re.findall(rb"(?i)\b[a-z0-9.-]+\.ts\.net\b", data):
                    if host not in (b"gateway.example.ts.net", b"example.ts.net", b"another.ts.net"):
                        raise ValueError(f"Check the Tailscale domain in {name}")
                info = zipfile.ZipInfo(PRODUCT_NAME + "/" + name)
                info.create_system = 0
                out.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
        digest = sha(stage.read_bytes())
        stage.replace(target)
        target.with_suffix(".zip.sha256").write_text(f"{digest}  {target.name}\n", "ascii")
    print(f"{target.name} ({len(MANIFEST)} entries, {target.stat().st_size:,} bytes)\n{digest}")
    return target


if __name__ == "__main__":
    build()
