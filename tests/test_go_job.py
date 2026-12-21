"""Independent Windows Go workspace-job process-tree regressions."""
import asyncio
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch

import win32api
import win32con
import win32event
import win32process

from gateway.config import ROOT, UserError
from gateway.workspace import go_job
from gateway.workspace.terminal import Output
from gateway.workspace.testjob import run_process

WATCHDOG = r'''
import os, sys, threading, time
def _self_timeout():
    time.sleep(20)
    os._exit(90)
threading.Thread(target=_self_timeout, daemon=True).start()
'''

WRITE = r'''
from pathlib import Path
def _write(name, text):
    with open(name + '.tmp', 'w', encoding='utf-8') as stream:
        stream.write(text)
    os.replace(name + '.tmp', name)
def _mark(kind):
    with open('events', 'a', encoding='utf-8') as stream:
        stream.write(kind + '\n')
'''

PARENT_INFO = r'''
import ctypes, json
from ctypes import wintypes
class _PBI(ctypes.Structure):
    _fields_ = [('ExitStatus', wintypes.DWORD), ('PebBaseAddress', ctypes.c_void_p),
                ('AffinityMask', ctypes.c_size_t), ('BasePriority', wintypes.LONG),
                ('UniqueProcessId', ctypes.c_size_t), ('InheritedFromUniqueProcessId', ctypes.c_size_t)]
_ntdll = ctypes.WinDLL('ntdll')
_kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, wintypes.DWORD,
    ctypes.POINTER(_PBI), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
_ntdll.NtQueryInformationProcess.restype = wintypes.LONG
_info = _PBI()
_status = _ntdll.NtQueryInformationProcess(_kernel32.GetCurrentProcess(), 0,
    ctypes.byref(_info), ctypes.sizeof(_info), None)
if _status != 0:
    raise OSError(_status)
_parent_pid = int(_info.InheritedFromUniqueProcessId)
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_parent = _kernel32.OpenProcess(0x1000, False, _parent_pid)
if not _parent:
    raise ctypes.WinError(ctypes.get_last_error())
try:
    _kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _size = wintypes.DWORD(1024)
    _buffer = ctypes.create_unicode_buffer(_size.value)
    if not _kernel32.QueryFullProcessImageNameW(_parent, 0, _buffer, ctypes.byref(_size)):
        raise ctypes.WinError(ctypes.get_last_error())
    _image = _buffer.value
finally:
    _kernel32.CloseHandle(_parent)
_write('child.pid', str(os.getpid()))
_write('parent.json', json.dumps({'pid': _parent_pid, 'name': os.path.basename(_image), 'image': _image}))
'''

TREE = WATCHDOG + WRITE + PARENT_INFO + r'''
import subprocess, sys
_label = sys.argv[1]
_mark('parent')
print(_label + '-parent', flush=True)
_grand_code = r"""''' + WATCHDOG + WRITE + r'''
import sys
_label = sys.argv[1]
_write('grand.pid', str(os.getpid()))
_mark('grand')
print(_label + '-grand', flush=True)
_deadline = time.monotonic() + 18
while not Path('release').exists() and time.monotonic() < _deadline:
    time.sleep(.02)
"""
_grand = subprocess.Popen([sys.executable, '-I', '-B', '-c', _grand_code, _label],
    cwd=os.getcwd(), stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
_deadline = time.monotonic() + 18
while not Path('release').exists() and time.monotonic() < _deadline:
    time.sleep(.02)
if not Path('release').exists():
    sys.exit(91)
print(_label + '-finished', flush=True)
'''


def process_entries():
    """Return Windows Toolhelp parent/image rows for identity verification."""
    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
            ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_size_t),
            ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
            ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', ctypes.c_long),
            ('dwFlags', wintypes.DWORD), ('szExeFile', wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32NextW.argtypes = kernel32.Process32FirstW.argtypes
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    entries = {}
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            entries[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return entries


def process_image(handle):
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    size = wintypes.DWORD(1024)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not kernel32.QueryFullProcessImageNameW(int(handle), 0, buffer, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer.value


@unittest.skipUnless(os.name == 'nt' and os.environ.get('DESKPIER_MCP_ENGINE') == 'go', 'Windows Go job')
class GoJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(prefix='Go job 中文 & ')
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.tasks = set()
        self.cancels = set()
        self.roots = set()
        self.addAsyncCleanup(self.cleanup)

    async def cleanup(self):
        for cancel in self.cancels:
            cancel.set()
        for root in self.roots:
            (root / 'release').touch(exist_ok=True)
        if self.tasks:
            await asyncio.wait_for(asyncio.gather(*self.tasks, return_exceptions=True), 20)

    def root(self, name):
        root = self.base / name
        root.mkdir()
        self.roots.add(root)
        return root

    def environment(self, **extra):
        env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC')
               if key in os.environ}
        env.update(extra)
        return env

    def start(self, root, script, *args, output=None, cancel=None, timeout=12):
        cancel = cancel or threading.Event()
        self.cancels.add(cancel)
        argv = [sys._base_executable, '-I', '-B', '-c', script, *args]
        task = asyncio.create_task(asyncio.to_thread(
            run_process, root, cancel, argv, self.environment(EXPLICIT='测试 & 1'), timeout, output,
        ))
        self.tasks.add(task)
        return task, cancel

    async def wait_file(self, path):
        async with asyncio.timeout(6):
            while not path.exists():
                await asyncio.sleep(.01)

    def pid_handle(self, path):
        handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(path.read_text('ascii')))
        self.addCleanup(handle.Close)
        return handle

    async def assert_exited(self, *handles):
        for handle in handles:
            result = await asyncio.to_thread(win32event.WaitForSingleObject, handle, 2500)
            self.assertEqual(result, win32event.WAIT_OBJECT_0)

    def test_missing_helper_never_falls_back_to_running_the_command(self):
        root = self.root('missing')
        command = [sys._base_executable, '-I', '-B', '-c', 'open("ran", "w").close()']
        with patch.object(go_job, 'RUNNER', root / 'missing.exe'):
            with self.assertRaisesRegex(UserError, '^无法完成项目测试。$'):
                run_process(root, threading.Event(), command, self.environment(), 3)
        self.assertFalse((root / 'ran').exists())

    def test_bad_result_cannot_return_unshared_or_ambiguous_output(self):
        for capture, raw in (
            (False, b'{"status":"completed","exit_code":0,"output":"eA==","truncated":false}'),
            (False, b'{"status":"completed","exit_code":true}'),
            (False, b'{"status":"completed","exit_code":-1}'),
            (True, b'{"status":"timed_out","output":""}'),
            (True, b'{"status":"completed","exit_code":0,"output":"abc?","truncated":false}'),
            (True, b'{"status":"completed","exit_code":0,"output":"","truncated":true}'),
            (True, b'{"status":"completed","exit_code":0,"exit_code":1,"output":"","truncated":false}'),
        ):
            with self.subTest(raw=raw), self.assertRaises((UserError, ValueError)):
                go_job._result(raw, capture)

    async def test_host_pipe_eof_before_and_after_commit(self):
        for commit in (False, True):
            root = self.root('after' if commit else 'before')
            script = WATCHDOG + WRITE + "_write('child.pid', str(os.getpid()))\ntime.sleep(12)"
            packet = dict(version=1, cwd=str(root), env=self.environment(), timeout_ms=12000,
                          argv=[sys._base_executable, '-I', '-B', '-c', script], capture=True)
            proc = await asyncio.create_subprocess_exec(
                str(go_job.RUNNER), cwd=root, env=self.environment(), creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                proc.stdin.write(json.dumps(packet).encode() + b'\n')
                self.assertEqual(await asyncio.wait_for(proc.stdout.read(1), 3), b'Y')
                self.assertFalse((root / 'child.pid').exists())
                if commit:
                    proc.stdin.write(b'G')
                    await self.wait_file(root / 'child.pid')
                    child = self.pid_handle(root / 'child.pid')
                proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 4)
                if commit:
                    await self.assert_exited(child)
                    self.assertEqual(json.loads(await proc.stdout.read()), {'status':'cancelled'})
                else:
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertFalse((root / 'child.pid').exists())
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def test_output_cap_counts_utf8_bytes_even_inside_a_character(self):
        code = "import sys;sys.stdout.buffer.write(b'x'*32767 + '中文'.encode())"
        task, _ = self.start(self.root('utf8'), code, output=Output())
        result = await asyncio.wait_for(task, 6)
        self.assertEqual(result, {'status':'completed', 'exit_code':0, 'output':'x'*32767 + '\ufffd', 'truncated':True})

    async def test_direct_parent_is_deskpier_job(self):
        root = self.root('parent')
        script = WATCHDOG + WRITE + PARENT_INFO + r'''
_deadline = time.monotonic() + 15
while not Path('release').exists() and time.monotonic() < _deadline:
    time.sleep(.02)
if not Path('release').exists():
    sys.exit(91)
'''
        task, _ = self.start(root, script, timeout=10)
        try:
            await self.wait_file(root / 'parent.json')
            info = json.loads((root / 'parent.json').read_text('utf-8'))
            child_pid = int((root / 'child.pid').read_text('ascii'))
            entries = process_entries()
            entry = entries.get(child_pid)
            parent = entries.get(info['pid'])
        finally:
            (root / 'release').touch(exist_ok=True)
        result = await asyncio.wait_for(task, 5)
        self.assertEqual(result, {'status': 'completed', 'exit_code': 0})
        self.assertEqual(info['name'].lower(), 'deskpier-job.exe')
        self.assertIsNotNone(entry)
        self.assertEqual(entry[0], info['pid'])
        self.assertEqual(entry[1].lower(), Path(sys._base_executable).name.lower())
        self.assertIsNotNone(parent)
        self.assertEqual(parent[0], os.getpid())
        self.assertEqual(parent[1].lower(), 'deskpier-job.exe')

    async def test_arguments_environment_cwd_and_merged_output(self):
        root = self.root('arguments 空格')
        script = WATCHDOG + r'''
import json, sys
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
print('OUT 中文', flush=True)
print('ERR 中文', file=sys.stderr, flush=True)
print(json.dumps({'args': sys.argv[1:], 'cwd': os.getcwd(), 'explicit': os.getenv('EXPLICIT'),
    'private': os.getenv('PRIVATE_PARENT'), 'engine': os.getenv('DESKPIER_MCP_ENGINE')}, ensure_ascii=False), flush=True)
'''
        arguments = ('', 'a"b', '中文 空格', '末端 \\')
        output = Output()
        with patch.dict(os.environ, {'PRIVATE_PARENT': 'ambient-secret', 'EXPLICIT': 'wrong-parent'}):
            task, _ = self.start(root, script, *arguments, output=output, timeout=8)
            result = await asyncio.wait_for(task, 6)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['exit_code'], 0)
        self.assertFalse(result['truncated'])
        text = result['output']
        self.assertLess(text.index('OUT 中文'), text.index('ERR 中文'))
        observed = json.loads(text.splitlines()[-1])
        self.assertEqual(observed['args'], list(arguments))
        self.assertEqual(os.path.normcase(observed['cwd']), os.path.normcase(str(root)))
        self.assertEqual(observed['explicit'], '测试 & 1')
        self.assertIsNone(observed['private'])
        self.assertIsNone(observed['engine'])

    async def test_overlimit_still_exits_and_nonshared_has_no_output(self):
        root = self.root('limits')
        script = WATCHDOG + r'''
import sys
os.write(1, b'X' * 70000)
os.write(2, b'Y' * 70000)
sys.exit(23)
'''
        task, _ = self.start(root, script, output=Output(), timeout=8)
        result = await asyncio.wait_for(task, 6)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['exit_code'], 23)
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['output'].encode('utf-8')), 32768)

        private = WATCHDOG + r'''
print('PRIVATE_OUTPUT_SHOULD_NOT_RETURN', flush=True)
'''
        task, _ = self.start(root, private, timeout=8)
        result = await asyncio.wait_for(task, 6)
        self.assertEqual(result, {'status': 'completed', 'exit_code': 0})
        self.assertNotIn('output', result)
        self.assertNotIn('truncated', result)

    async def test_parallel_cancellation_reaps_only_one_tree_and_never_mixes_output(self):
        root_a, root_b = self.root('a'), self.root('b')
        output_a, output_b = Output(), Output()
        task_a, cancel_a = self.start(root_a, TREE, 'A', output=output_a, timeout=15)
        task_b, _ = self.start(root_b, TREE, 'B', output=output_b, timeout=15)
        for root in (root_a, root_b):
            await self.wait_file(root / 'parent.json')
            await self.wait_file(root / 'grand.pid')
        a_child, a_grand = self.pid_handle(root_a / 'child.pid'), self.pid_handle(root_a / 'grand.pid')
        b_child, b_grand = self.pid_handle(root_b / 'child.pid'), self.pid_handle(root_b / 'grand.pid')

        cancel_a.set()
        self.assertEqual((await asyncio.wait_for(task_a, 5))['status'], 'cancelled')
        await self.assert_exited(a_child, a_grand)
        self.assertFalse(task_b.done())
        (root_b / 'release').touch()
        result_b = await asyncio.wait_for(task_b, 6)
        self.assertEqual(result_b['status'], 'completed')
        self.assertEqual(result_b['exit_code'], 0)
        await self.assert_exited(b_child, b_grand)
        text_a, text_b = output_a.result()['output'], result_b['output']
        self.assertNotIn('B-', text_a)
        self.assertNotIn('A-', text_b)
        self.assertIn('B-parent', text_b)
        self.assertIn('B-grand', text_b)
        self.assertIn('B-finished', text_b)
        events_a = (root_a / 'events').read_text('utf-8').splitlines()
        self.assertEqual(events_a.count('parent'), 1)
        self.assertEqual(events_a.count('grand'), 1)

    async def test_verified_helper_death_raises_fixed_error_reaps_and_never_replays(self):
        root = self.root('helper')
        task, _ = self.start(root, TREE, 'HELPER', output=Output(), timeout=15)
        await self.wait_file(root / 'parent.json')
        await self.wait_file(root / 'grand.pid')
        info = json.loads((root / 'parent.json').read_text('utf-8'))
        child_pid = int((root / 'child.pid').read_text('ascii'))
        helper_pid = info['pid']
        expected = ROOT / '.tmp' / 'go-dev' / 'deskpier-job.exe'
        entries = process_entries()
        helper_entry, child_entry = entries.get(helper_pid), entries.get(child_pid)
        if (info['name'].lower() != 'deskpier-job.exe' or not expected.is_file()
                or not helper_entry or not child_entry
                or helper_entry[0] != os.getpid() or helper_entry[1].lower() != 'deskpier-job.exe'
                or child_entry[0] != helper_pid):
            self.skipTest('No strictly verified dedicated deskpier-job helper for this run')

        child_handle = self.pid_handle(root / 'child.pid')
        grand_handle = self.pid_handle(root / 'grand.pid')
        access = win32con.SYNCHRONIZE | win32con.PROCESS_TERMINATE | 0x1000
        try:
            helper = win32api.OpenProcess(access, False, helper_pid)
        except win32api.error:
            self.skipTest('Cannot open the identified helper without ambiguity')
        self.addCleanup(helper.Close)
        image = process_image(helper)
        confirmed = process_entries()
        if (os.path.normcase(image) != os.path.normcase(str(expected))
                or os.path.normcase(info['image']) != os.path.normcase(str(expected))
                or confirmed.get(helper_pid) != helper_entry or confirmed.get(child_pid) != child_entry):
            self.skipTest('Helper identity changed before termination; no process was signaled')

        # The handle, full image, direct test-host parent and direct child link all match.
        win32process.TerminateProcess(helper, 17)
        await self.assert_exited(helper)
        with self.assertRaises(UserError) as caught:
            await asyncio.wait_for(task, 6)
        self.assertEqual(str(caught.exception), '无法完成项目测试。')
        await self.assert_exited(child_handle, grand_handle)
        await asyncio.sleep(.15)
        events = (root / 'events').read_text('utf-8').splitlines()
        self.assertEqual(events.count('parent'), 1)
        self.assertEqual(events.count('grand'), 1)


if __name__ == '__main__':
    unittest.main()
