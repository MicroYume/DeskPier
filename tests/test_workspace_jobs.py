"""Fixed background unittest runner on isolated synthetic projects."""

import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from gateway.config import UserError
from gateway.workspace.testjob import command_preview, run_job


@unittest.skipUnless(os.name == "nt", "Windows background test jobs")
class TestJobTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="gateway-testjob-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "tests").mkdir()
        self.cancel = threading.Event()

    def write_test(self, source):
        (self.root / "tests" / "test_sample.py").write_text(textwrap.dedent(source), "utf8")

    def assert_process_stopped(self, pid):
        import pywintypes
        import win32api
        import win32con
        import win32event

        try:
            process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        except pywintypes.error as exc:
            self.assertEqual(exc.winerror, 87)
        else:
            try:
                self.assertEqual(win32event.WaitForSingleObject(process, 1000), win32event.WAIT_OBJECT_0)
            finally:
                process.Close()

    def test_fixed_preview_does_not_start_a_process(self):
        with patch("_winapi.CreateProcess", side_effect=AssertionError("preview executed")):
            preview = command_preview()
        self.assertIn(subprocess.list2cmdline([sys.executable]), preview)
        for argument in ("-I", "-B", "-c"):
            self.assertIn(argument, preview)
        self.assertNotIn(str(self.root), preview)
        with self.assertRaises(TypeError):
            run_job(self.root, self.cancel, command="user text")

    def test_actual_success_has_restricted_environment_and_no_output_or_pycache(self):
        (self.root / "tests" / "helper.py").write_text("VALUE = 42\n", "utf8")
        self.write_test(
            """
            import os
            import sys
            import unittest
            import helper

            class Success(unittest.TestCase):
                def test_success(self):
                    print("PRIVATE_STDOUT")
                    print("PRIVATE_STDERR", file=sys.stderr)
                    self.assertEqual(helper.VALUE, 42)
                    self.assertNotIn("PRIVATE_SECRET", os.environ)
                    self.assertNotIn("PYTHONPATH", os.environ)
                    self.assertTrue(sys.flags.isolated)
                    self.assertTrue(sys.dont_write_bytecode)
            """
        )
        with patch.dict(os.environ, {"PRIVATE_SECRET": "private", "PYTHONPATH": "private"}, clear=False):
            found = run_job(self.root, self.cancel, timeout=15)
        self.assertEqual(found, {"status": "completed", "exit_code": 0})
        self.assertNotIn("PRIVATE", str(found))
        self.assertFalse((self.root / "tests" / "__pycache__").exists())

    def test_actual_failure_is_completed_without_exception_details(self):
        self.write_test(
            """
            import sys
            import unittest

            class Failure(unittest.TestCase):
                def test_failure(self):
                    print("PRIVATE_FAILURE_OUTPUT")
                    print("PRIVATE_FAILURE_ERROR", file=sys.stderr)
                    self.fail("PRIVATE_ASSERTION")
            """
        )
        found = run_job(self.root, self.cancel, timeout=15)
        self.assertEqual(found, {"status": "completed", "exit_code": 1})
        self.assertNotIn("PRIVATE", str(found))

    def test_empty_suite_has_a_distinct_exit_code(self):
        found = run_job(self.root, self.cancel, timeout=15)
        self.assertEqual(found, {"status": "completed", "exit_code": 5})

    def test_already_cancelled_never_creates_a_process(self):
        self.cancel.set()
        with patch("_winapi.CreateProcess", side_effect=AssertionError("process created")):
            found = run_job(self.root, self.cancel)
        self.assertEqual(found, {"status": "cancelled"})

    def test_running_cancel_ends_the_process_tree(self):
        self.write_test(
            """
            import subprocess
            import sys
            import time
            import unittest
            from pathlib import Path

            class Running(unittest.TestCase):
                def test_running(self):
                    child = subprocess.Popen(
                        [sys.executable, "-B", "-c", "import time;time.sleep(60)"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    Path("child.pid").write_text(str(child.pid), "ascii")
                    Path("started").write_text("started", "ascii")
                    child.wait()
            """
        )
        outcomes = []
        errors = []

        def run():
            try:
                outcomes.append(run_job(self.root, self.cancel, timeout=30))
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run, name="isolated-testjob-test", daemon=True)
        worker.start()
        deadline = time.monotonic() + 8
        while not (self.root / "started").exists() and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((self.root / "started").exists(), errors)
        self.cancel.set()
        worker.join(5)
        self.assertFalse(worker.is_alive(), errors)
        self.assertEqual(errors, [])
        self.assertEqual(outcomes, [{"status": "cancelled"}])

        pid = int((self.root / "child.pid").read_text("ascii"))
        self.assert_process_stopped(pid)

    def test_normal_exit_also_ends_a_descendant(self):
        self.write_test(
            """
            import subprocess
            import sys
            import unittest
            from pathlib import Path

            class ParentExits(unittest.TestCase):
                def test_parent_exits(self):
                    child = subprocess.Popen(
                        [sys.executable, "-B", "-c", "import time;time.sleep(60)"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    Path("orphan.pid").write_text(str(child.pid), "ascii")
            """
        )
        found = run_job(self.root, self.cancel, timeout=15)
        self.assertEqual(found, {"status": "completed", "exit_code": 0})
        self.assert_process_stopped(int((self.root / "orphan.pid").read_text("ascii")))

    def test_timeout_ends_a_running_job(self):
        self.write_test(
            """
            import time
            import unittest
            from pathlib import Path

            class Slow(unittest.TestCase):
                def test_slow(self):
                    Path("timeout-started").write_text("started", "ascii")
                    time.sleep(60)
            """
        )
        started = time.monotonic()
        found = run_job(self.root, self.cancel, timeout=0.25)
        self.assertEqual(found, {"status": "timed_out"})
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue((self.root / "timeout-started").exists())

    def test_infrastructure_errors_are_fixed_and_timeout_is_validated(self):
        for failure in (OSError("private infrastructure detail"), TypeError("private API detail")):
            with self.subTest(failure=type(failure).__name__):
                with patch("_winapi.CreateProcess", side_effect=failure):
                    with self.assertRaises(UserError) as caught:
                        run_job(self.root, self.cancel)
                self.assertNotIn("private", str(caught.exception))
        for timeout in (0, -1, True, float("nan"), float("inf"), "1", 10**1000):
            with self.subTest(timeout=timeout):
                with self.assertRaises(UserError):
                    run_job(self.root, self.cancel, timeout=timeout)


if __name__ == "__main__":
    unittest.main()
