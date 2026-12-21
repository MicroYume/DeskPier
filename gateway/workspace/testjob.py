"""Fixed unittest command and shared Windows process-tree lifetime management."""

import math
import os
import subprocess
import sys
import time

from ..config import UserError

if os.name == "nt":
    import _winapi
    import msvcrt
    import win32event
    import win32job
    import win32process

CODE = (
    "import os,sys,unittest;"
    # -I ignores the working directory. Add just the approved root for project imports.
    "sys.path.insert(0,os.getcwd());"
    "suite=unittest.defaultTestLoader.discover('tests');"
    "sys.exit(5 if suite.countTestCases()==0 else "
    "0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1)"
)
TASK = (sys.executable, "-I", "-B", "-c", CODE)
ERROR = "无法完成项目测试。"
POLL = 0.05
OUTPUT_LIMIT = 32 * 1024


def command_preview():
    """Return the exact fixed command, without a project path or process creation."""
    return subprocess.list2cmdline(TASK)


def _environment():
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC")
    }
    env["PATH"] = system32
    return env


def _terminate(job):
    win32job.TerminateJobObject(job, 1)
    deadline = time.monotonic() + 1
    while win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]:
        if time.monotonic() >= deadline:
            raise ValueError("Test job did not stop")
        time.sleep(0.01)


def _completed(job, process):
    exit_code = win32process.GetExitCodeProcess(process)
    _terminate(job)
    return {"status": "completed", "exit_code": exit_code}


def run_job(root, cancel, *, timeout=120):
    """Run only tests/ unittest discovery; a Job Object bounds its lifetime, not its access."""
    return run_process(root, cancel, TASK, _environment(), timeout)


def run_process(root, cancel, argv, env, timeout, output=None):
    """Only explicitly authorized shell jobs use a bounded output sink."""
    if os.name != "nt" or isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise UserError(ERROR)
    try:
        valid_timeout = math.isfinite(timeout) and timeout > 0
    except (OverflowError, ValueError):
        valid_timeout = False
    if not valid_timeout:
        raise UserError(ERROR)
    if cancel.is_set():
        return {"status": "cancelled"}

    if os.environ.get('DESKPIER_MCP_ENGINE') == 'go':
        # A broken pipe can mean the command already ran. Never replay on Python.
        try:
            from . import go_job
            return go_job.run(root, cancel, argv, env, timeout, output is not None)
        except Exception:
            raise UserError(ERROR) from None

    job = None
    process = None
    thread = None
    descriptors = []
    reader = None
    try:
        job = win32job.CreateJobObject(None, "")
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, kind)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, info)

        descriptors.append(os.open(os.devnull, os.O_RDONLY))
        if output is None:
            descriptors.append(os.open(os.devnull, os.O_WRONLY))
        else:
            reader, writer = os.pipe()
            descriptors.append(writer)
        handles = [msvcrt.get_osfhandle(item) for item in descriptors]
        for item in handles:
            os.set_handle_inheritable(item, True)
        # The extended handle list inherits only stdin and the output handle, never other gateway handles.
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= _winapi.STARTF_USESTDHANDLES
        startup.hStdInput = handles[0]
        startup.hStdOutput = handles[1]
        startup.hStdError = handles[1]
        startup.lpAttributeList = {"handle_list": handles}
        try:
            process, thread, _, _ = _winapi.CreateProcess(
                argv[0],
                subprocess.list2cmdline(argv),
                None,
                None,
                True,
                subprocess.CREATE_NO_WINDOW | win32process.CREATE_SUSPENDED,
                env,
                str(root),
                startup,
            )
        finally:
            while descriptors:
                os.close(descriptors.pop())

        try:
            win32job.AssignProcessToJobObject(job, process)
        except BaseException:
            win32process.TerminateProcess(process, 1)
            raise
        if cancel.is_set():
            _terminate(job)
            return {"status": "cancelled"}
        win32process.ResumeThread(thread)
        _winapi.CloseHandle(thread)
        thread = None

        deadline = time.monotonic() + timeout
        while True:
            if cancel.is_set():
                _terminate(job)
                return {"status": "cancelled"}
            remaining = deadline - time.monotonic()
            interval = POLL
            if reader is not None:
                # A busy writer must not starve cancellation and deadline checks.
                interval = 0 if output.drain(reader) else 0.01
            wait = win32event.WaitForSingleObject(process, max(0, int(min(interval, remaining) * 1000)))
            if wait == win32event.WAIT_OBJECT_0:
                if cancel.is_set():
                    _terminate(job)
                    return {"status": "cancelled"}
                break
            if wait != win32event.WAIT_TIMEOUT:
                raise ValueError("Test job wait failed")
            if remaining <= 0:
                if win32event.WaitForSingleObject(process, 0) == win32event.WAIT_OBJECT_0:
                    break
                _terminate(job)
                return {"status": "timed_out"}
        outcome = _completed(job, process)
        if reader is not None:
            output.drain(reader)
            outcome.update(output.result())
        return outcome
    except Exception:
        raise UserError(ERROR) from None
    finally:
        if reader is not None:
            os.close(reader)
        for item in descriptors:
            try:
                os.close(item)
            except OSError:
                pass
        if job is not None:
            try:
                job.Close()
            except Exception:
                pass
        if process is not None:
            try:
                win32event.WaitForSingleObject(process, 1000)
            except Exception:
                pass
        if thread is not None:
            try:
                _winapi.CloseHandle(thread)
            except OSError:
                pass
        if process is not None:
            try:
                _winapi.CloseHandle(process)
            except OSError:
                pass
