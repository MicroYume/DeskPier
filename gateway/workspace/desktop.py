"""Native picker for the local admin panel and one fixed, explicitly approved test task."""

import ctypes
import sys
import threading
from ctypes import wintypes

from ..config import UserError
from . import testjob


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
    result = testjob.run_process(root, threading.Event(), TASK, testjob._environment(), 30)
    if result['status'] == 'timed_out':
        raise UserError("测试超过 30 秒，已停止。")
    return result['exit_code']
