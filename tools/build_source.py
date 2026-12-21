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
    "启动网关-Go试用.bat",
    ".gitignore",
    "README.md",
    "requirements.txt",
    "docs/使用指南.md",
    "docs/本地工作区.md",
    "docs/连续调用测试.md",
    "docs/本地工作区.png",
    "docs/审批预览.png",
    "docs/便携版使用说明.txt",
    "core/go.mod",
    "core/go.sum",
    "core/cmd/deskpier/main_windows.go",
    "core/cmd/deskpier/main_windows_test.go",
    "core/cmd/deskpier/tray_windows.go",
    "core/internal/bridge/child_windows.go",
    "core/internal/localfs/basic.go",
    "core/internal/localfs/discovery.go",
    "core/internal/localfs/localfs.go",
    "core/internal/localfs/localfs_test.go",
    "core/internal/localfs/log.go",
    "core/internal/localfs/skillscan.go",
    "core/internal/localfs/toolcheck.go",
    "core/internal/localfs/tools.go",
    "core/internal/localfs/tree.go",
    "core/internal/localfs/version.go",
    "core/internal/native/access_windows.go",
    "core/internal/native/actions_windows.go",
    "core/internal/native/address_preference_windows.go",
    "core/internal/native/address_preference_windows_test.go",
    "core/internal/native/app_windows.go",
    "core/internal/native/app_windows_test.go",
    "core/internal/native/config_windows.go",
    "core/internal/native/continuity_windows.go",
    "core/internal/native/continuity_windows_test.go",
    "core/internal/native/draft_windows.go",
    "core/internal/native/draft_windows_test.go",
    "core/internal/native/fixed_connector_windows_test.go",
    "core/internal/native/fixed_probe_windows.go",
    "core/internal/native/guard_windows_test.go",
    "core/internal/native/history_windows.go",
    "core/internal/native/history_windows_test.go",
    "core/internal/native/http_windows.go",
    "core/internal/native/import_windows.go",
    "core/internal/native/import_windows_test.go",
    "core/internal/native/picker_windows.go",
    "core/internal/native/picker_windows_test.go",
    "core/internal/native/integration_windows_test.go",
    "core/internal/native/journal_windows.go",
    "core/internal/native/maintenance_windows_test.go",
    "core/internal/native/migrate_windows.go",
    "core/internal/native/migrate_windows_test.go",
    "core/internal/native/panel_windows_test.go",
    "core/internal/native/scan_windows.go",
    "core/internal/native/scan_windows_test.go",
    "core/internal/native/skills_windows.go",
    "core/internal/native/skills_windows_test.go",
    "core/internal/native/tools_windows.go",
    "core/internal/native/tunnel_windows.go",
    "core/internal/native/tunnel_windows_test.go",
    "core/internal/native/ui/index.html",
    "core/internal/native/ui/overview.js",
    "core/internal/native/ui/panel.css",
    "core/internal/native/ui/panel.js",
    "core/internal/native/workspace_windows_test.go",
    "core/internal/skillpack/materialize.go",
    "core/internal/skillpack/skillpack_test.go",
    "core/internal/skillpack/validate.go",
    "core/internal/winjob/execute_windows.go",
    "core/internal/winjob/execute_windows_test.go",
    "tools/start-native.ps1",
    "启动网关-Python兼容.bat",
    "停止网关-Python兼容.bat",
    "临时公网联调-Python兼容.bat",
    "core/internal/winjob/start_windows.go",
    "core/internal/textscan/pipe.go",
    "core/internal/textscan/log.go",
    "core/internal/textscan/search.go",
    "core/internal/textscan/scan_test.go",
    "core/cmd/deskpier-job/main_windows.go",
    "core/cmd/deskpier-job/main_windows_test.go",
    "core/cmd/deskpier-http/main.go",
    "core/cmd/deskpier-http/listener_windows.go",
    "core/cmd/deskpier-http/listener_other.go",
    "core/cmd/deskpier-http/main_test.go",
    "core/cmd/deskpier-http/tools.go",
    "core/cmd/deskpier-http/tools_test.go",
    "core/cmd/deskpier-http/routes.go",
    "core/cmd/deskpier-http/routes_test.go",
    "core/cmd/deskpier-stdio/main.go",
    "core/cmd/deskpier-stdio/child_windows.go",
    "core/cmd/deskpier-stdio/child_other.go",
    "core/cmd/deskpier-stdio/mux.go",
    "core/cmd/deskpier-stdio/mux_test.go",
    "core/cmd/deskpier-stdio/main_test.go",
    "core/internal/bridge/bridge.go",
    "core/internal/bridge/parent.go",
    "core/internal/bridge/stdio_test.go",
    "core/internal/bridge/discovery_test.go",
    "core/internal/bridge/lifecycle_test.go",
    "tools/go-dev.ps1",
    "tools/start-go.ps1",
    "tests/test_stdio_engine.py",
    "tests/test_stdio_shared.py",
    "tests/test_stdio_node.py",
    "tests/test_go_http.py",
    "tests/test_go_http_dispatch.py",
    "tests/test_go_routes.py",
    "tests/test_go_job.py",
    "tests/test_go_scan.py",
    "tests/fixtures/stdio_probe.py",
    "tools/build_portable.py",
    "tools/build_source.py",
    "tools/smoke_portable.py",
    "tools/workspace_chain.py",
    "tools/windows-runtime.lock",
    "tests/test_desktop.py",
    "tests/test_gateway.py",
    "tests/test_tool_calls.py",
    "tests/test_vision_probe.py",
    "web/.gitignore",
    "web/package.json",
    "web/package-lock.json",
    "web/tsconfig.json",
    "web/vite.config.ts",
    "web/preview.html",
    "web/preview.js",
    "web/README.md",
    "web/tests/model.test.mjs",
    "web/tests/check_panel.py",
    "web/src/AddService.vue",
    "web/src/console/console.css",
    "web/src/console/library.css",
    "web/src/console/FixedConnection.vue",
    "web/src/console/fixed-connection.css",
    "web/src/console/Addresses.vue",
    "web/src/console/addresses.css",
    "web/src/console/Library.vue",
    "web/src/console/LocalSkills.vue",
    "web/src/console/local-skills.css",
    "web/src/console/PermissionsEditor.vue",
    "web/src/console/service-controls.css",
    "web/src/console/tool-call-rows.css",
    "web/src/console/tool-permissions.css",
    "web/src/console/ToolCallRows.vue",
    "web/src/console/ToolHistory.vue",
    "web/src/console/ToolPermissions.vue",
    "web/src/Dashboard.vue",
    "web/src/IssueList.vue",
    "web/src/main.ts",
    "web/src/model.ts",
    "web/src/RouteMap.vue",
    "web/src/ServiceRow.vue",
    "web/src/style.css",
    "web/src/WorkspaceDetail.vue",
    "tests/test_skills.py",
    "tests/test_local_skills.py",
    "tests/test_address_lifecycle.py",
    "tests/test_library.py",
    "tests/test_fixed.py",
    "tests/test_addresses.py",
    "tests/test_address_availability.py",
    "tests/test_address_record.py",
    "tests/test_fixed_gateway_independent.py",
    "tests/test_library_guards.py",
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
