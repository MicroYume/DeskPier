"""Native picker for the local admin panel and one fixed, explicitly approved test task."""

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes

from ..config import UserError


def pick_directory():
    # Native shell dialog; the embeddable Python distribution has no Tk.
    class Browse(ctypes.Structure):
        _fields_ = [
            ("owner", wintypes.HWND),
            ("root", ctypes.c_void_p),
            ("name", wintypes.LPWSTR),
            ("title", wintypes.LPCWSTR),
            ("flags", wintypes.UINT),
            ("callback", ctypes.c_void_p),
            ("data", wintypes.LPARAM),
            ("image", ctypes.c_int),
        ]

    shell = ctypes.WinDLL("shell32")
    ole = ctypes.WinDLL("ole32")
    shell.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell.SHGetPathFromIDListEx.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    if ole.CoInitializeEx(None, 2) not in (0, 1):
        raise UserError("无法打开选择窗口，请手动填写完整路径。")
    item = None
    try:
        name = ctypes.create_unicode_buffer(260)
        options = Browse(
            None, None, ctypes.cast(name, wintypes.LPWSTR), "选择要添加的工作区文件夹", 0x51, None, 0, 0
        )
        item = shell.SHBrowseForFolderW(ctypes.byref(options))
        if not item:
            return ""
        result = ctypes.create_unicode_buffer(32768)
        if not shell.SHGetPathFromIDListEx(item, result, len(result), 0):
            raise UserError("请选择本机文件夹。")
        return result.value
    finally:
        if item:
            ole.CoTaskMemFree(item)
        ole.CoUninitialize()


TASK = [sys.executable, "-I", "-m", "unittest", "discover", "-s", "tests"]


def run_tests(root):
    """Run trusted Python projects only. A job bounds lifetime, it is not a sandbox."""
    import win32event
    import win32job
    import win32process

    job = win32job.CreateJobObject(None, "")
    try:
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, kind)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, info)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC")
        }
        env["PATH"] = os.path.join(os.environ["SystemRoot"], "System32")
        proc, thread, _, _ = win32process.CreateProcess(
            TASK[0],
            subprocess.list2cmdline(TASK),
            None,
            None,
            False,
            subprocess.CREATE_NO_WINDOW | win32process.CREATE_SUSPENDED,
            env,
            str(root),
            win32process.STARTUPINFO(),
        )
        try:
            try:
                win32job.AssignProcessToJobObject(job, proc)
            except Exception:
                win32process.TerminateProcess(proc, 1)
                raise
            win32process.ResumeThread(thread)
            if win32event.WaitForSingleObject(proc, 30000) != win32event.WAIT_OBJECT_0:
                raise UserError("测试超过 30 秒，已停止。")
            return win32process.GetExitCodeProcess(proc)
        finally:
            thread.Close()
            proc.Close()
    finally:
        job.Close()
