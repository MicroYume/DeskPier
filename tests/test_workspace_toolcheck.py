"""Fixed PowerShell availability checks; fake tools are never executed."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateway.config import UserError
from gateway.workspace.toolcheck import check_tools, preview


EXPECTED = {"python", "node", "npm", "git", "pwsh", "uv"}
FILES = {"python": "python.exe", "node": "node.exe", "npm": "npm.cmd", "git": "git.exe", "pwsh": "pwsh.exe", "uv": "uv.exe"}


def temp(case):
    folder = tempfile.TemporaryDirectory(prefix="gateway-toolcheck-")
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


@unittest.skipUnless(os.name == "nt", "Windows PowerShell tool check")
class ToolCheckTests(unittest.TestCase):
    def setUp(self):
        isolated_path = patch.dict(os.environ, {"PATH": ""}, clear=False)
        isolated_path.start()
        self.addCleanup(isolated_path.stop)

    def test_preview_and_actual_missing_tools(self):
        with patch("gateway.workspace.toolcheck.subprocess.run", side_effect=AssertionError("preview executed")):
            command = preview()
        powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        self.assertIn(str(powershell), command)
        self.assertIn("-NoProfile", command)
        self.assertIn("-NonInteractive", command)
        self.assertIn("GATEWAY_TOOLCHECK_CANDIDATES", command)
        self.assertNotIn("$env:PATH", command)
        self.assertNotIn("ExecutionPolicy", command)
        self.assertNotIn("Bypass", command)
        for function in (preview, check_tools):
            with self.subTest(function=function.__name__), self.assertRaises(TypeError):
                function("user text")
        with patch.dict(os.environ, {"PATH": ""}, clear=False):
            found = check_tools()
        self.assertEqual(set(found), {"tools"})
        self.assertEqual(set(found["tools"]), EXPECTED)
        self.assertTrue(all(type(value) is bool and not value for value in found["tools"].values()))
        self.assertNotIn(os.environ.get("SystemRoot", "missing"), str(found))

    def test_actual_fake_tools_exist_but_never_execute(self):
        root = temp(self)
        marker = root / "executed.txt"
        for filename in FILES.values():
            (root / filename).write_text(f'@echo off\r\necho executed>"{marker}"\r\n', "utf8")
        with patch.dict(os.environ, {"PATH": str(root)}, clear=False):
            found = check_tools()
        self.assertEqual(found["tools"], {name: True for name in EXPECTED})
        self.assertFalse(marker.exists())
        self.assertNotIn(str(root), str(found))

    def test_environment_is_bounded_and_cannot_change_fixed_command(self):
        root = temp(self)
        before = preview()
        output = "".join(f"{name}=false\n" for name in FILES)
        completed = subprocess.CompletedProcess([], 0, stdout=output, stderr="not returned")
        entries = [r"\\server\share", ".", "relative", "C:relative", str(root / ".." / "escape")]
        for index in range(70):
            folder = root / f"path-{index}"
            folder.mkdir()
            (folder / "python.exe").write_text("not executed", "utf8")
            entries.append(str(folder))
        variables = {
            "PATH": os.pathsep.join(entries),
            "PSModulePath": str(root / "user-modules"),
            "GATEWAY_TOOLCHECK_CANDIDATES": "python|C:\\user-supplied.exe",
            "PRIVATE_SECRET": "must-not-pass",
            "USER_TEXT": "' ; invoke something",
        }
        with patch.dict(os.environ, variables, clear=False):
            with patch("gateway.workspace.toolcheck.subprocess.run", return_value=completed) as run:
                found = check_tools()
            self.assertEqual(preview(), before)
        self.assertEqual(found["tools"], {name: False for name in EXPECTED})
        kwargs = run.call_args.kwargs
        environment = kwargs["env"]
        system32 = Path(os.environ["SystemRoot"]) / "System32"
        self.assertEqual(environment["PATH"], str(system32))
        self.assertEqual(environment["PSModulePath"], str(system32 / "WindowsPowerShell" / "v1.0" / "Modules"))
        candidates = environment["GATEWAY_TOOLCHECK_CANDIDATES"].split(os.pathsep)
        self.assertEqual(len(candidates), 64)
        self.assertTrue(all(item.startswith("python|") for item in candidates))
        self.assertIn(str(root / "path-0" / "python.exe"), candidates[0])
        self.assertNotIn("path-64", environment["GATEWAY_TOOLCHECK_CANDIDATES"])
        self.assertNotIn("user-supplied", environment["GATEWAY_TOOLCHECK_CANDIDATES"])
        self.assertNotIn(str(root), environment["PATH"])
        self.assertNotIn("PRIVATE_SECRET", environment)
        self.assertNotIn("USER_TEXT", environment)
        self.assertLessEqual(sum(len(key) + len(value) + 2 for key, value in environment.items()), 32767)
        self.assertEqual(kwargs["cwd"], str(system32))
        self.assertEqual(kwargs["timeout"], 10)
        self.assertFalse(kwargs["shell"])
        self.assertEqual(subprocess.list2cmdline(run.call_args.args[0]), before)

    def test_junction_and_parent_components_are_not_followed(self):
        import _winapi

        root = temp(self)
        outside = temp(self)
        marker = outside / "executed.txt"
        for filename in FILES.values():
            (outside / filename).write_text(f'@echo off\r\necho executed>"{marker}"\r\n', "utf8")
        junction = root / "junction"
        _winapi.CreateJunction(str(outside), str(junction))
        for candidate in (str(junction), str(root / ".." / outside.name)):
            with self.subTest(candidate=candidate), patch.dict(os.environ, {"PATH": candidate}, clear=False):
                found = check_tools()
            self.assertEqual(found["tools"], {name: False for name in EXPECTED})
            self.assertFalse(marker.exists())
            self.assertNotIn(str(outside), str(found))

    def test_reparse_tool_file_metadata_is_not_followed(self):
        import stat
        from gateway.workspace import storage

        root = temp(self)
        candidate = root / "python.exe"
        for filename in FILES.values():
            (root / filename).write_text("not executed", "utf8")
        real_create = storage.win.CreateFile
        real_info = storage.win.GetFileInformationByHandle
        opened = {}

        def create(path, *args, **kwargs):
            item = real_create(path, *args, **kwargs)
            if Path(path) == candidate:
                opened["candidate"] = item
            return item

        def info(item):
            data = real_info(item)
            if item is opened.get("candidate"):
                fields = list(data)
                fields[0] |= stat.FILE_ATTRIBUTE_REPARSE_POINT
                return tuple(fields)
            return data

        with patch.dict(os.environ, {"PATH": str(root)}, clear=False):
            with patch("gateway.workspace.storage.win.CreateFile", side_effect=create):
                with patch("gateway.workspace.storage.win.GetFileInformationByHandle", side_effect=info):
                    found = check_tools()
        self.assertEqual(found["tools"], {name: name != "python" for name in EXPECTED})

    def test_handles_pin_candidates_and_close_after_return_or_timeout(self):
        root = temp(self)
        candidate = root / "python.exe"
        candidate.write_text("not executed", "utf8")
        output = "".join(f"{name}={str(name == 'python').lower()}\n" for name in FILES)

        def inspect_locked(*args, **kwargs):
            with self.assertRaises(OSError):
                candidate.unlink()
            with self.assertRaises(OSError):
                root.rename(root.with_name(root.name + "-renamed"))
            return subprocess.CompletedProcess([], 0, stdout=output, stderr="")

        with patch.dict(os.environ, {"PATH": str(root)}, clear=False):
            with patch("gateway.workspace.toolcheck.subprocess.run", side_effect=inspect_locked):
                found = check_tools()
            self.assertEqual(found["tools"], {name: name == "python" for name in EXPECTED})
            candidate.unlink()
            candidate.write_text("still not executed", "utf8")
            with patch(
                "gateway.workspace.toolcheck.subprocess.run",
                side_effect=subprocess.TimeoutExpired("powershell", 10),
            ):
                with self.assertRaises(UserError):
                    check_tools()
        candidate.unlink()

    def test_process_errors_bad_output_and_timeout_have_one_fixed_error(self):
        failures = [
            OSError("private operating system detail"),
            subprocess.TimeoutExpired("powershell", 10),
        ]
        messages = []
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with patch("gateway.workspace.toolcheck.subprocess.run", side_effect=failure):
                    with self.assertRaises(UserError) as caught:
                        check_tools()
                messages.append(str(caught.exception))
                self.assertNotIn("private", str(caught.exception))
        outputs = [
            subprocess.CompletedProcess([], 1, stdout="", stderr="private process detail"),
            subprocess.CompletedProcess([], 0, stdout="python=true\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="python=true\nC:\\private=false\n", stderr=""),
        ]
        for completed in outputs:
            with self.subTest(returncode=completed.returncode, output=completed.stdout):
                with patch("gateway.workspace.toolcheck.subprocess.run", return_value=completed):
                    with self.assertRaises(UserError) as caught:
                        check_tools()
                messages.append(str(caught.exception))
                self.assertNotIn("private", str(caught.exception))
        self.assertEqual(len(set(messages)), 1)


if __name__ == "__main__":
    unittest.main()
