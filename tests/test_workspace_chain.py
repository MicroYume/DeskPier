"""Behavior tests for the read-only workspace chain generator and a real MCP client."""

import asyncio
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import httpx

from gateway.config import ROOT, Store
from gateway.runtime import Hub
from gateway.server import bind, serve


def load_generator():
    path = ROOT / "tools" / "workspace_chain.py"
    spec = importlib.util.spec_from_file_location("workspace_chain_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_tool(name):
    path = ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


def load_source_builder():
    return load_tool("build_source")


def temporary(case, prefix="gateway-chain-"):
    folder = tempfile.TemporaryDirectory(prefix=prefix)
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


class GeneratorTests(unittest.TestCase):
    def setUp(self):
        self.module = load_generator()
        self.parent = temporary(self)

    def generate(self, steps, output, *, expect=0, mode=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        arguments = []
        if steps is not None:
            arguments.extend(["--steps", str(steps)])
        if mode is not None:
            arguments.extend(["--mode", mode])
        arguments.extend(["--out", str(output)])
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = self.module.main(arguments)
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, expect, stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def test_lengths_unicode_paths_and_workspace_selection(self):
        for steps in (5, 10, 30, 100):
            with self.subTest(steps=steps):
                target = self.parent / f"样本 目录 {steps}" / "结果 文件夹"
                target.parent.mkdir()
                output, error = self.generate(steps, target)
                self.assertFalse(error)
                files = list(target.iterdir())
                self.assertEqual(len(files), steps)
                self.assertTrue(all(p.is_file() for p in files))
                self.assertTrue(all(p.suffix == ".txt" for p in files))
                self.assertTrue((target / "start.txt").is_file())

                current = "start.txt"
                visited = []
                for expected in range(1, steps + 1):
                    self.assertNotIn(current, visited)
                    visited.append(current)
                    raw = (target / current).read_bytes()
                    text = raw.decode("utf-8")
                    self.assertNotIn("\r", text)
                    match = re.fullmatch(
                        r"STEP: (\d+)\nNEXT: ([^\r\n]+)\n", text
                    )
                    if expected < steps:
                        self.assertIsNotNone(match, text)
                        self.assertEqual(int(match[1]), expected)
                        current = match[2]
                        self.assertNotIn("/", current)
                        self.assertNotIn("\\", current)
                        self.assertTrue((target / current).is_file())
                    else:
                        self.assertIsNone(match, text)
                        final = re.fullmatch(
                            r"STEP: (\d+)\nCHECKSUM: ([A-Za-z0-9_-]+)\n",
                            text,
                        )
                        self.assertIsNotNone(final, text)
                        self.assertEqual(int(final[1]), steps)
                        self.assertGreaterEqual(len(final[2]), 22)
                        self.assertIn(final[2], output)
                self.assertEqual(len(set(visited)), steps)
                self.assertEqual(set(visited), {p.name for p in files})

                # This generated directory is valid for the real workspace selector.
                from gateway.workspace import inspect_folder

                self.assertEqual(inspect_folder(str(target)).path, str(target))

    def test_default_is_five_and_each_round_changes_names_and_checksum(self):
        first = self.parent / "第一轮"
        second = self.parent / "第二轮"
        first_output, _ = self.generate(None, first)
        before = {p.name: p.read_bytes() for p in first.iterdir()}
        _, error = self.generate(None, first, expect=2)
        self.assertIn("已存在", error)
        self.assertEqual({p.name: p.read_bytes() for p in first.iterdir()}, before)
        second_output, _ = self.generate(None, second)
        self.assertEqual(len(list(first.iterdir())), 5)
        self.assertNotEqual(
            {p.name for p in first.iterdir()},
            {p.name for p in second.iterdir()},
        )
        first_final = re.search(r"CHECKSUM: ([A-Za-z0-9_-]+)", first_output)[1]
        second_final = re.search(r"CHECKSUM: ([A-Za-z0-9_-]+)", second_output)[1]
        self.assertNotEqual(first_final, second_final)

    def test_conflicts_keep_every_existing_file_and_invalid_steps_write_nothing(self):
        target = self.parent / "不得覆盖"
        target.mkdir()
        original = target / "已有文件.txt"
        original.write_bytes("保留我\r\n".encode("utf-8"))
        _, error = self.generate(5, target, expect=2)
        self.assertIn("已存在", error)
        self.assertEqual(list(target.iterdir()), [original])
        self.assertEqual(original.read_bytes(), "保留我\r\n".encode("utf-8"))

        self.generate(5, target, expect=2)
        self.assertEqual(list(target.iterdir()), [original])
        for invalid in (0, 1, 4, 6, 9, 11, 29, 31, 99, 101, -5, "5.0", "abc", ""):
            for point in (self.parent / f"错误-{invalid}", target):
                with self.subTest(steps=invalid, output=point.name):
                    _, error = self.generate(invalid, point, expect=2)
                    self.assertTrue(error)
            self.assertFalse((self.parent / f"错误-{invalid}").exists())
            self.assertEqual(list(target.iterdir()), [original])
            self.assertEqual(original.read_bytes(), "保留我\r\n".encode("utf-8"))

    def test_prompt_has_only_entry_rules_and_answer_is_separate(self):
        target = self.parent / "含 空格 和 中文"
        output, _ = self.generate(5, target)
        _, prompt = output.split("PROMPT_BEGIN\n", 1)
        prompt = prompt.split("PROMPT_END", 1)[0]
        self.assertIn("start.txt", prompt)
        self.assertIn("read_text", prompt)
        self.assertIn("最后", prompt)
        self.assertNotIn("RESUME_BEGIN", output)
        self.assertNotIn(str(target), prompt)
        self.assertNotIn(str(target.parent), prompt)
        self.assertNotIn("CHECKSUM", prompt)
        self.assertNotIn("终点校验值", prompt)
        answer = output.split("ANSWER_BEGIN\n", 1)[1].split("ANSWER_END", 1)[0]
        self.assertIn("CHECKSUM", answer)
        for path in target.iterdir():
            if path.name != "start.txt":
                self.assertNotIn(path.name, prompt)

    def test_draft_prompt_separates_local_answer_and_edit_rules(self):
        for steps in (5, 10, 30):
            with self.subTest(steps=steps):
                target = self.parent / f"草稿 {steps}"
                output, error = self.generate(steps, target, mode="draft")
                self.assertFalse(error)
                self.assertEqual(len(list(target.iterdir())), steps)
                answer = output.split("ANSWER_BEGIN\n", 1)[1].split("ANSWER_END", 1)[0]
                checksum = re.search(r"CHECKSUM: ([A-Za-z0-9_-]+)", answer)[1]
                prompt = output.split("PROMPT_BEGIN\n", 1)[1].split("PROMPT_END", 1)[0]
                self.assertNotIn("RESUME_BEGIN", output)
                self.assertIn("read_text", prompt)
                self.assertIn("edit_text", prompt)
                self.assertIn("write_text", prompt)
                self.assertIn("STEP: ", prompt)
                self.assertIn("DONE:", prompt)
                self.assertIn("result.txt", prompt)
                self.assertIn("NEXT", prompt)
                self.assertIn("pending", prompt)
                self.assertNotIn(checksum, prompt)
                self.assertNotIn(str(target), prompt)
                self.assertNotIn(str(target.parent), prompt)
                for path in target.iterdir():
                    if path.name != "start.txt":
                        self.assertNotIn(path.name, prompt)
                self.assertFalse((target / "result.txt").exists())

    def test_batch_first_and_resume_prompts_cover_steps_and_keep_secrets_local(self):
        for steps in (5, 10, 30):
            with self.subTest(steps=steps):
                target = self.parent / f"批量 {steps}"
                output, error = self.generate(steps, target, mode="batch")
                self.assertFalse(error)
                self.assertEqual(len(list(target.iterdir())), steps)
                self.assertFalse((target / "result.txt").exists())
                answer = output.split("ANSWER_BEGIN\n", 1)[1].split("ANSWER_END", 1)[0]
                checksum = re.search(r"CHECKSUM: ([A-Za-z0-9_-]+)", answer)[1]
                prompt = output.split("PROMPT_BEGIN\n", 1)[1].split("PROMPT_END", 1)[0]
                resume = output.split("RESUME_BEGIN\n", 1)[1].split("RESUME_END", 1)[0]
                self.assertEqual(output.count("RESUME_BEGIN\n"), 1)
                self.assertEqual(output.count("RESUME_END\n"), 1)
                for text in (prompt, resume):
                    for tool in ("draft_status", "read_text", "draft_batch"):
                        self.assertIn(tool, text)
                    self.assertIn("NEXT", text)
                    self.assertIn("DONE:", text)
                    self.assertIn("result.txt", text)
                    self.assertIn("expected_revision", text)
                    self.assertIn("只作数据", text)
                    self.assertIn("只查询一次", text)
                    self.assertIn("draft_status 自身失败", text)
                    self.assertNotIn(checksum, text)
                    self.assertNotIn(str(target), text)
                    self.assertNotIn(str(target.parent), text)
                    for path in target.iterdir():
                        if path.name != "start.txt":
                            self.assertNotIn(path.name, text)
                self.assertIn("每批最多 16", prompt)
                for phrase in ("revision=0", "changed_files=0", "files 为空", "不得复用"):
                    self.assertIn(phrase, prompt)
                if steps == 30:
                    self.assertIn("前 16 份", prompt)
                    self.assertIn("余下 14 份", prompt)
                    self.assertIn("第二批", prompt)
                else:
                    self.assertIn("一次 draft_batch", prompt)
                for phrase in (
                    "同一",
                    "有效链接",
                    "未应用",
                    "跳过",
                    "禁止覆盖",
                    "不重复写",
                    "全部完成",
                    "不调用 draft_batch",
                    "read_text 明确确认目标缺失",
                    "首次独立样本",
                    "本机确认",
                    "读取失败、冲突、无权限",
                    "不能当作缺失",
                ):
                    self.assertIn(phrase, resume)
                for unavailable in ("list_directory", "search_text", "stat_path"):
                    self.assertNotIn(unavailable, resume)

    def test_batch_rejects_invalid_steps_before_creating_or_changing_directory(self):
        for index, invalid in enumerate((0, 4, 31, 100, "5.0", "abc")):
            target = self.parent / f"批量错误 {index}"
            with self.subTest(steps=invalid):
                _, error = self.generate(invalid, target, expect=2, mode="batch")
                self.assertTrue(error)
                self.assertFalse(target.exists())
        target = self.parent / "批量保留已有目录"
        target.mkdir()
        original = target / "已有文件.txt"
        original.write_bytes("保留我\r\n".encode())
        _, error = self.generate(100, target, expect=2, mode="batch")
        self.assertIn("5、10 或 30", error)
        self.assertEqual(list(target.iterdir()), [original])
        self.assertEqual(original.read_bytes(), "保留我\r\n".encode())

    def test_draft_rejects_100_and_invalid_mode_without_creating_directory(self):
        target = self.parent / "不得创建草稿目录"
        _, error = self.generate(100, target, expect=2, mode="draft")
        self.assertIn("草稿", error)
        self.assertFalse(target.exists())
        _, error = self.generate(5, target, expect=2, mode="invalid")
        self.assertTrue(error)
        self.assertFalse(target.exists())
        target.mkdir()
        original = target / "已有文件.txt"
        original.write_bytes("保留我\r\n".encode())
        _, error = self.generate(100, target, expect=2, mode="draft")
        self.assertIn("草稿", error)
        self.assertEqual(list(target.iterdir()), [original])
        self.assertEqual(original.read_bytes(), "保留我\r\n".encode())
        output, error = self.generate(100, self.parent / "只读一百步")
        self.assertFalse(error)
        self.assertIn("read_text", output)


class SourceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.module = load_source_builder()
        self.parent = temporary(self)

    def test_guides_cover_draft_lifecycle_and_source_portable_distinction(self):
        readme = (ROOT / "README.md").read_text("utf-8")
        workspace = (ROOT / "docs" / "本地工作区.md").read_text("utf-8")
        chain = (ROOT / "docs" / "连续调用测试.md").read_text("utf-8")
        portable = (ROOT / "docs" / "便携版使用说明.txt").read_text("utf-8")
        app = (ROOT / "gateway" / "static" / "app.js").read_text("utf-8")
        guides = [readme, workspace, chain, portable]
        beginner_path = ROOT / "从零开始.md"
        if beginner_path.is_file():
            guides.append(beginner_path.read_text("utf-8"))
        for text in guides:
            self.assertIn("内存草稿", text)
            self.assertIn("应用全部改动", text)
            self.assertIn("生成 Gemini 连接地址", text)
            self.assertIn("兼容连接", text)
            self.assertIn("hybrid", text)
            self.assertIn("standard", text)
            self.assertIn("默认只读", text)
        # The same primary action now lives on the Vue service row, not a classic DOM button.
        row = (ROOT / "web" / "src" / "ServiceRow.vue").read_text("utf-8")
        self.assertIn("key: 'issue', label: '生成连接地址'", row)
        self.assertIn("commands.issue = () => confirmWorkspaceConnection(b)", app)
        self.assertIn("issueLink(b.id, true, connection.tools, connection.mode", app)
        self.assertIn("<summary>兼容连接</summary>", app)
        self.assertIn("<summary>高级兼容连接</summary>", app)
        self.assertIn("workspace_hybrid_link_tools", app)
        self.assertIn("function workspaceConnection(b)", app)
        self.assertIn("function ordinaryWorkspaceBehavior(b, tools)", app)
        self.assertIn("function legacyHybridNotice(b)", app)
        self.assertIn("function compatibilityGuide(b)", app)
        self.assertIn("当前工作区已完成 OAuth 配对", app)
        self.assertIn("当前权限没有可用于临时地址的工具", app)
        for tool in ("read_text", "edit_text", "write_text"):
            self.assertIn(tool, readme)
        self.assertIn("docs/连续调用测试.md", readme)
        self.assertIn("生成普通临时地址", readme)
        self.assertIn("生成普通临时地址", workspace)
        self.assertIn("生成普通临时地址", portable)
        for text in (readme, workspace, portable):
            self.assertNotIn("生成工作区临时地址", text)
        self.assertIn("旧预览", workspace)
        self.assertIn("未应用", workspace)
        self.assertIn("上次修改未完成", portable)
        self.assertIn("tools/workspace_chain.py", portable)
        self.assertNotIn(".venv", portable)
        self.assertIn("--mode draft", chain)
        self.assertIn("--mode batch", chain)
        self.assertIn("RESUME_BEGIN", chain)
        self.assertIn("## 8. 批量草稿五步测试\n", chain)
        self.assertIn("### 对话中断后继续\n", chain)
        self.assertIn("首轮", chain)
        self.assertIn("续接", chain)
        self.assertIn("本机确认", chain)
        self.assertIn("result.txt", chain)
        self.assertIn("PROMPT_BEGIN", chain)
        self.assertIn("ANSWER_BEGIN", chain)
        self.assertIn("100", chain)
        self.assertIn("真实 Gemini 网页成绩待实测", chain)
        self.assertIn("每一步用 read_text", chain)
        self.assertNotIn("保证连续", chain)
        self.assertIn("不承诺连续调用次数、无弹窗", chain)

    def test_release_naming_uses_runtime_version_and_shared_product(self):
        portable = load_tool("build_portable")
        smoke = load_tool("smoke_portable")
        expected = "DeskPier-1.8.0"
        self.assertEqual(self.module.PRODUCT_NAME, "DeskPier")
        self.assertEqual(portable.PRODUCT_NAME, "DeskPier")
        self.assertEqual(smoke.PRODUCT_NAME, "DeskPier")
        self.assertEqual(portable.release_version(), "1.8.0")
        self.assertEqual(self.module.archive_name("source"), expected + "-source.zip")
        self.assertEqual(portable.archive_name("windows-x64"), expected + "-windows-x64.zip")

    def test_source_manifest_includes_runtime_and_fixtures(self):
        self.assertTrue((ROOT / "web/build/overview.js").read_bytes() ==
                        (ROOT / "core/internal/native/ui/overview.js").read_bytes(),
                        "Run the web build to update the embedded Go console.")
        required = self.required_sources()
        self.assertLessEqual(required, set(self.module.MANIFEST))
        for name in self.module.MANIFEST:
            self.assertTrue((ROOT / name).is_file(), name)
        self.assertLessEqual({'gateway/static/capture.js', 'gateway/workspace/terminal.py',
                              'gateway/tool_calls.py', 'gateway/skills.py', 'gateway/library.py', 'gateway/stdio.py',
                              'gateway/go_http.py', 'gateway/workspace/go_job.py', 'gateway/workspace/go_scan.py',
                              'gateway/skill_discovery.py', 'gateway/skill_packages.py', 'gateway/skill_runner.py',
                              'web/build/overview.js'}, set(self.module.SOURCES))

    @staticmethod
    def required_sources():
        return {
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
            "gateway/static/capture.js",
            "gateway/static/gateway.ico",
            "gateway/tool_calls.py",
            "tests/test_tool_calls.py",
            "gateway/stdio.py", "tests/test_stdio_engine.py", "tests/test_stdio_shared.py", "tests/fixtures/stdio_probe.py",
            "gateway/go_http.py", "tests/test_go_http.py", "tests/test_stdio_node.py",
            "tests/test_go_http_dispatch.py", "tests/test_go_routes.py", "tests/test_go_job.py",
            "gateway/workspace/go_job.py", "core/internal/winjob/start_windows.go",
            "gateway/workspace/go_scan.py", "tests/test_go_scan.py",
            *(f"core/internal/textscan/{name}.go" for name in ("pipe", "log", "search", "scan_test")),
            "core/cmd/deskpier-job/main_windows.go", "core/cmd/deskpier-job/main_windows_test.go",
            *(f"core/cmd/deskpier-http/{name}.go" for name in (
                "main", "listener_windows", "listener_other", "main_test", "tools", "tools_test", "routes", "routes_test")),
            "启动网关-Go试用.bat", "tools/go-dev.ps1", "tools/start-go.ps1", "core/go.mod", "core/go.sum",
            *(f"core/cmd/deskpier-stdio/{name}.go" for name in (
                "main", "child_windows", "child_other", "main_test", "mux", "mux_test")),
            *(f"core/internal/bridge/{name}.go" for name in (
                "bridge", "parent", "stdio_test", "discovery_test", "lifecycle_test")),
            "tests/test_skills.py", "tests/test_library.py", "tests/test_library_guards.py",
            "tests/test_local_skills.py", "tests/test_address_lifecycle.py",
            "web/src/console/LocalSkills.vue", "web/src/console/local-skills.css",
            "web/src/main.ts", "web/src/console/Library.vue", "web/package-lock.json",
            "web/tests/check_panel.py", "web/tests/model.test.mjs",
            *(f"gateway/workspace/{module}.py" for module in (
                "agent", "inspection", "discovery", "image", "running", "testjob", "toolcheck", "terminal", "command_log")),
            *(f"tests/test_workspace_{module}.py" for module in (
                "inspect", "discovery", "image", "jobs", "toolcheck", "terminal", "capture", "wait", "command_log")),
            "tools/workspace_chain.py",
            "tools/build_portable.py",
            "tools/smoke_portable.py",
            "tests/test_workspace_chain.py",
            "docs/使用指南.md",
            "docs/连续调用测试.md",
        }

    def test_source_manifest_and_offline_snapshot(self):
        required = self.required_sources()
        self.assertLessEqual(required, set(self.module.MANIFEST))
        self.assertNotIn("从零开始.md", self.module.MANIFEST)
        self.assertEqual(len(self.module.MANIFEST), len(set(self.module.MANIFEST)))
        for name in self.module.MANIFEST:
            self.assertFalse(name.startswith(("协作记录/", ".state/", ".venv/", ".tmp/", "dist/")), name)
            self.assertNotIn(name, {"servers.json", "项目交接.md"})

        output = self.parent / "snapshot-output"
        forbidden_dist = self.parent / "must-not-use-existing-dist"
        self.module.DIST = forbidden_dist
        with redirect_stdout(io.StringIO()):
            archive_path = self.module.build(output)
        self.assertEqual(archive_path.parent, output)
        self.assertEqual(archive_path.name, "DeskPier-1.8.0-source.zip")
        self.assertEqual(
            archive_path.with_suffix(".zip.sha256").read_text("ascii").split()[1], archive_path.name
        )
        self.assertFalse(forbidden_dist.exists())
        snapshot = self.parent / "snapshot"
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            self.assertEqual(len(names), len(set(names)))
            for required_name in required:
                self.assertIn("DeskPier/" + required_name, names)
            self.assertFalse(any("协作记录" in name or "/.state/" in name for name in names))
            self.assertFalse(any(name.startswith("Gemini-MCP-Gateway/") for name in names))
            self.assertNotIn("DeskPier/从零开始.md", names)
            archive.extractall(snapshot)
        source = snapshot / "DeskPier"
        self.assertFalse((source / "从零开始.md").exists())
        self.assertIn("连续", (source / "docs" / "连续调用测试.md").read_text("utf-8"))

        sample = self.parent / "snapshot-draft-sample"
        generated = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(source / "tools" / "workspace_chain.py"),
             "--mode", "draft", "--steps", "5", "--out", str(sample)],
            cwd=source, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(generated.returncode, 0, generated.stderr)
        self.assertEqual(len(list(sample.iterdir())), 5)
        self.assertIn("DONE:", generated.stdout)
        self.assertIn("result.txt", generated.stdout)
        answer = generated.stdout.split("ANSWER_BEGIN\n", 1)[1].split("ANSWER_END", 1)[0]
        prompt = generated.stdout.split("PROMPT_BEGIN\n", 1)[1].split("PROMPT_END", 1)[0]
        checksum = re.search(r"CHECKSUM: ([A-Za-z0-9_-]+)", answer)[1]
        self.assertNotIn(checksum, prompt)

        verified = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "unittest", "discover",
             "-s", "tests", "-p", "test_workspace_chain.py",
             "-k", "guides_cover_draft_lifecycle_and_source_portable_distinction",
             "-k", "lengths_unicode_paths_and_workspace_selection",
             "-k", "real_mcp_follows_thirty_steps_from_returned_text_only", "-v"],
            cwd=source, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertIn("Ran 3 tests", verified.stderr)
        self.assertIn("guides_cover_draft_lifecycle_and_source_portable_distinction", verified.stderr)


@unittest.skipUnless(sys.platform == "win32", "Windows workspace")
class McpChainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.module = load_generator()
        self.parent = temporary(self)
        self.root = self.parent / "MCP 链 样本"
        generated = io.StringIO()
        with redirect_stdout(generated), redirect_stderr(io.StringIO()):
            self.assertEqual(
                self.module.main(["--steps", "30", "--out", str(self.root)]), 0
            )
        answer = generated.getvalue().split("ANSWER_BEGIN\n", 1)[1].split("ANSWER_END", 1)[0]
        self.expected_checksum = re.fullmatch(
            r"目标步数: 30\n入口: start\.txt\n终点校验值: CHECKSUM: ([A-Za-z0-9_-]+)\n",
            answer,
        )[1]
        self.store = Store(temporary(self) / "servers.json")
        self.store.settings.servers["demo"].enabled = False
        self.hub = Hub(self.store, "https://gateway.example.ts.net:8443")
        socks = [bind(0) for _ in range(3)]
        self.local = f"http://127.0.0.1:{socks[0].getsockname()[1]}"
        self.panel = f"http://127.0.0.1:{socks[1].getsockname()[1]}"
        ready = asyncio.Event()
        self.task = asyncio.create_task(serve(self.hub, socks, ready.set))
        await asyncio.wait_for(ready.wait(), 6)
        self.client = httpx.AsyncClient(timeout=40, trust_env=False)
        self.sid = (await self.api("add-folder", sid="", path=str(self.root)))["id"]
        await self.api("tools", allowed=["read_text"])

    async def asyncTearDown(self):
        await self.client.aclose()
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 20)

    async def api(self, operation, **params):
        response = await self.client.post(
            self.panel + "/api/" + operation,
            json={"id": getattr(self, "sid", ""), **params},
            headers={"Authorization": "Bearer " + self.hub.admin_token},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def rpc(self, name=None, **arguments):
        response = await self.client.post(
            self.local + "/mcp/" + self.sid,
            headers={
                "Authorization": "Bearer "
                + self.hub.backends[self.sid].local_token,
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call" if name else "tools/list",
                "params": {"name": name, "arguments": arguments} if name else {},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    async def test_real_mcp_follows_thirty_steps_from_returned_text_only(self):
        listed = await self.rpc()
        self.assertEqual([tool["name"] for tool in listed["tools"]], ["read_text"])
        current = "start.txt"
        calls = 0
        final_step = None
        checksum = None
        for expected in range(1, 31):
            result = await self.rpc("read_text", path=current)
            calls += 1
            self.assertFalse(result.get("isError"), result)
            data = json.loads(result["content"][0]["text"])
            text = data["text"]
            step = re.search(r"(?m)^STEP: (\d+)$", text)
            self.assertIsNotNone(step, text)
            self.assertEqual(int(step[1]), expected)
            if expected < 30:
                following = re.fullmatch(
                    r"STEP: \d+\nNEXT: ([^\r\n]+)\n", text
                )
                self.assertIsNotNone(following, text)
                # The only route to the next file is this actual MCP response.
                current = following[1]
            else:
                final = re.fullmatch(
                    r"STEP: (\d+)\nCHECKSUM: ([A-Za-z0-9_-]+)\n", text
                )
                self.assertIsNotNone(final, text)
                final_step, checksum = int(final[1]), final[2]
        self.assertEqual(calls, 30)
        self.assertEqual(final_step, 30)
        self.assertEqual(checksum, self.expected_checksum)
        denied = await self.rpc("list_directory")
        self.assertTrue(denied.get("isError"), denied)
        denied = await self.rpc("write_text", path="new.txt", text="no")
        self.assertTrue(denied.get("isError"), denied)
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual(len(list(self.root.iterdir())), 30)


if __name__ == "__main__":
    unittest.main()
