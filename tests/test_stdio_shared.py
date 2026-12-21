"""Two ordinary stdio services must stay independent when Go shares one worker."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateway.config import ROOT, Service, Store, UserError
from gateway.runtime import Hub, caller


class StdioSharedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(prefix='stdio-shared-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cwd = {}
        for key in ('a', 'b'):
            self.cwd[key] = self.root / key
            self.cwd[key].mkdir()
        store = Store(self.root / 'servers.json', self.root / 'missing.toml')
        store.settings.servers = {
            key: Service(
                command=sys._base_executable,
                cwd=str(self.cwd[key]),
                args=['-I', '-B', str(ROOT / 'tests/fixtures/stdio_probe.py'), key.upper()],
                env={'MODE': 'stop-test', 'EXPLICIT': '测试 & 1'},
                allowed_tools=['echo'], adapter='standard',
            ) for key in ('a', 'b')
        }
        self.hub = Hub(store, 'https://example.invalid')
        self.backends = {key: self.hub.backends[key] for key in ('a', 'b')}
        self.tasks = set()
        self.addAsyncCleanup(self.cleanup)

    async def cleanup(self):
        for root in self.cwd.values():
            (root / 'release').touch(exist_ok=True)
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.hub.close()

    def events(self, key):
        path = self.cwd[key] / 'events'
        return path.read_text('utf-8').splitlines() if path.exists() else []

    def child_pid(self, key):
        return int((self.cwd[key] / 'child.pid').read_text('ascii'))

    async def start_both(self):
        await asyncio.wait_for(asyncio.gather(
            self.backends['a'].start(), self.backends['b'].start()
        ), 12)
        for key in ('a', 'b'):
            self.assertEqual(self.backends[key].state, 'running')
            self.assertEqual(list(self.backends[key].tools), ['echo', 'blocked'])

    async def call(self, key, arguments):
        backend = self.backends[key]
        caller.set((False, backend.local_token))
        return await asyncio.wait_for(backend.call('echo', arguments), 5)

    def start_call(self, key, arguments):
        backend = self.backends[key]
        caller.set((False, backend.local_token))
        task = asyncio.create_task(backend.call('echo', arguments))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def wait_for_call(self, key, count):
        async with asyncio.timeout(5):
            while self.events(key).count('echo') < count:
                await asyncio.sleep(.01)

    def assert_result(self, result, arguments, key):
        self.assertFalse(result.isError, result)
        self.assertEqual(result.structuredContent['arguments'], arguments)
        self.assertEqual(result.structuredContent['argv'], [key.upper()])
        self.assertTrue(result.structuredContent['configured'])

    async def test_hold_crash_and_restart_are_isolated_between_services(self):
        await self.start_both()
        original = {key: self.child_pid(key) for key in ('a', 'b')}
        hold_arguments = {'mode': 'hold', 'request': 'a-hold'}
        holding = self.start_call('a', hold_arguments)
        await self.wait_for_call('a', 1)

        independent_arguments = {'request': 'b-while-a-holds'}
        independent = await self.call('b', independent_arguments)
        self.assert_result(independent, independent_arguments, 'b')
        self.assertFalse(holding.done())
        (self.cwd['a'] / 'release').touch()
        self.assert_result(await asyncio.wait_for(holding, 5), hold_arguments, 'a')
        self.assertEqual(self.events('a').count('echo'), 1)
        self.assertEqual(self.events('b').count('echo'), 1)

        crashed = await self.call('a', {'mode': 'crash', 'request': 'a-crash'})
        self.assertTrue(crashed.isError)
        await asyncio.wait_for(asyncio.shield(self.backends['a'].task), 6)
        self.assertEqual(self.backends['a'].state, 'error')
        self.assertEqual(self.backends['b'].state, 'running')
        self.assertEqual(self.child_pid('b'), original['b'])
        after_crash = {'request': 'b-after-a-crash'}
        self.assert_result(await self.call('b', after_crash), after_crash, 'b')
        self.assertEqual(self.events('a').count('started'), 1)
        self.assertEqual(self.events('a').count('echo'), 2)
        self.assertEqual(self.events('b').count('echo'), 2)

        await asyncio.wait_for(self.backends['a'].action('restart', {}), 10)
        self.assertEqual(self.backends['a'].state, 'running')
        self.assertNotEqual(self.child_pid('a'), original['a'])
        self.assertEqual(self.child_pid('b'), original['b'])
        self.assertEqual(self.events('a').count('started'), 2)
        self.assertEqual(self.events('a').count('echo'), 2)
        self.assertEqual(self.events('b').count('started'), 1)
        self.assertEqual(self.events('b').count('echo'), 2)

        after_restart = {'request': 'b-after-a-restart'}
        self.assert_result(await self.call('b', after_restart), after_restart, 'b')
        explicit_a = {'request': 'a-explicit-after-restart'}
        self.assert_result(await self.call('a', explicit_a), explicit_a, 'a')
        self.assertEqual(self.events('a').count('echo'), 3)
        self.assertEqual(self.events('b').count('echo'), 3)
        self.assertEqual(self.events('a').count('started'), 2)
        self.assertEqual(self.events('b').count('started'), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows service tree')
    async def test_two_services_have_distinct_children_and_one_engine_parent(self):
        await self.start_both()
        children = {key: self.child_pid(key) for key in ('a', 'b')}
        self.assertNotEqual(children['a'], children['b'])
        entries = windows_process_entries()
        chains = {key: windows_parent_chain(entries, pid) for key, pid in children.items()}
        parents = {key: chain[0][1] for key, chain in chains.items()}
        self.assertEqual(
            parents['a'], parents['b'],
            f"two services have different Go parent processes: {parents['a']} != {parents['b']}",
        )
        if os.environ.get('DESKPIER_MCP_ENGINE') != 'go':
            self.assertEqual(parents['a'], os.getpid())
            return
        for chain in chains.values():
            self.assertGreaterEqual(len(chain), 2)
            self.assertEqual(chain[1][0], parents['a'])
            self.assertEqual(chain[1][2].lower(), 'deskpier-stdio.exe')
            self.assertIn(os.getpid(), [entry[0] for entry in chain])

    def process_handle(self, pid):
        import win32api
        import win32con

        handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        self.addCleanup(handle.Close)
        return handle

    @unittest.skipUnless(os.name == 'nt' and os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Windows Go supervisor')
    async def test_stop_reaps_only_this_tree_and_last_stop_releases_core(self):
        import win32event

        a, b = self.backends.values()
        a.spec.env['MODE'] = 'tree'
        await self.start_both()
        parent = windows_process_entries()[self.child_pid('b')][0]
        worker = self.process_handle(parent)
        leaf = self.process_handle(int((self.cwd['a'] / 'descendant.pid').read_text('ascii')))
        await asyncio.wait_for(a.stop(), 5)
        self.assertEqual(await asyncio.to_thread(win32event.WaitForSingleObject, leaf, 1000), 0)
        self.assertEqual(win32event.WaitForSingleObject(worker, 0), win32event.WAIT_TIMEOUT)
        self.assert_result(await self.call('b', {}), {}, 'b')
        await asyncio.wait_for(b.stop(), 5)
        self.assertEqual(win32event.WaitForSingleObject(worker, 1000), 0)

    async def test_stop_before_owner_runs_releases_start_waiter(self):
        a, b = self.backends.values()
        await b.start()
        await asyncio.wait_for(asyncio.gather(a.start(), a.stop()), 2)
        self.assertEqual(a.state, 'stopped')
        self.assertEqual(self.events('a'), [])
        self.assert_result(await self.call('b', {}), {}, 'b')

    async def test_stop_during_handshake_and_failed_discovery_leave_peer_online(self):
        a, b = self.backends.values()
        await b.start()
        peer = self.child_pid('b')
        a.spec.env['MODE'] = 'slow-start'
        starting = asyncio.create_task(a.start())
        self.tasks.add(starting)
        async with asyncio.timeout(5):
            while 'started' not in self.events('a'):
                await asyncio.sleep(.01)
        self.assert_result(await self.call('b', {}), {}, 'b')
        await asyncio.wait_for(a.stop(), 5)
        await asyncio.wait_for(starting, 2)
        a.spec.env['MODE'] = 'duplicate'
        with self.assertRaises(UserError):
            await asyncio.wait_for(a.start(), 5)
        self.assert_result(await self.call('b', {}), {}, 'b')
        self.assertEqual(self.child_pid('b'), peer)
        self.assertEqual(self.events('a').count('started'), 2)

    @unittest.skipUnless(os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Go supervisor')
    async def test_oversized_launch_rejected_without_breaking_shared_transport(self):
        a, b = self.backends.values()
        await b.start()
        a.spec.env['BIG'] = '中' * 1_500_000
        with self.assertRaises(UserError):
            await asyncio.wait_for(a.start(), 5)
        self.assert_result(await self.call('b', {}), {}, 'b')
        self.assertEqual(self.events('a'), [])

    @unittest.skipUnless(os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Go supervisor')
    async def test_cancel_before_open_write_does_not_abort_other_channels(self):
        from gateway.stdio import _Channel

        a, b = self.backends.values()
        await b.start()
        entered = asyncio.Event()
        write = _Channel.write

        async def stall(channel, op, message=None):
            if op == 'open':
                entered.set()
                await asyncio.Event().wait()
            await write(channel, op, message)

        with patch.object(_Channel, 'write', stall):
            starting = asyncio.create_task(a.start())
            self.tasks.add(starting)
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(a.stop(), 5)
            await asyncio.wait_for(starting, 2)
        self.assert_result(await self.call('b', {}), {}, 'b')
        self.assertEqual(self.events('a'), [])

    @unittest.skipUnless(os.name == 'nt' and os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Windows Go supervisor')
    async def test_worker_loss_disconnects_all_and_never_replays(self):
        import mcp.client.stdio as sdk
        import win32event
        from gateway.stdio import WORKER

        created = []
        spawn = sdk._create_platform_compatible_process

        async def observe(*args, **kwargs):
            proc = await spawn(*args, **kwargs)
            if Path(kwargs['command']) == WORKER:
                created.append(proc)
            return proc

        with patch.object(sdk, '_create_platform_compatible_process', observe):
            await self.start_both()
        self.assertEqual(len(created), 1)
        children = [self.process_handle(self.child_pid(k)) for k in 'ab']
        for backend in self.backends.values():
            await backend.action('public', {'confirm': ['echo']})
        task = self.start_call('a', {'mode': 'hold'})
        await self.wait_for_call('a', 1)
        created[0].kill()  # The exact subprocess created by this fixture, never by PID lookup.
        self.assertTrue((await asyncio.wait_for(task, 4)).isError)
        for backend, child in zip(self.backends.values(), children):
            await asyncio.wait_for(asyncio.shield(backend.task), 5)
            self.assertEqual(backend.state, 'error')
            self.assertIsNone(backend.grant)
            self.assertEqual(win32event.WaitForSingleObject(child, 1000), 0)
        await self.backends['a'].start()
        self.assert_result(await self.call('a', {}), {}, 'a')
        self.assertEqual(self.events('a').count('echo'), 2)
        self.assertEqual(self.events('b').count('started'), 1)


def windows_process_entries():
    """Return Toolhelp rows only for following the two fixture child parent chains."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ('dwSize', wintypes.DWORD),
            ('cntUsage', wintypes.DWORD),
            ('th32ProcessID', wintypes.DWORD),
            ('th32DefaultHeapID', ctypes.c_size_t),
            ('th32ModuleID', wintypes.DWORD),
            ('cntThreads', wintypes.DWORD),
            ('th32ParentProcessID', wintypes.DWORD),
            ('pcPriClassBase', ctypes.c_long),
            ('dwFlags', wintypes.DWORD),
            ('szExeFile', wintypes.WCHAR * 260),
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


def windows_parent_chain(entries, pid):
    chain = []
    for _ in range(8):
        if pid in {entry[0] for entry in chain}:
            raise AssertionError('cycle in fixture process parent chain')
        if pid not in entries:
            chain.append((pid, 0, ''))
            break
        parent, executable = entries[pid]
        chain.append((pid, parent, executable))
        if not parent:
            break
        pid = parent
    return chain


if __name__ == '__main__':
    unittest.main()
