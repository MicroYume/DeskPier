"""Same stdio contract in both engines. Set DESKPIER_MCP_ENGINE=go after building the worker."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateway.config import ROOT, Service, Store, UserError
from gateway.runtime import Hub, caller


class StdioEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(prefix='MCP 中文 & ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        store = Store(self.root / 'servers.json', self.root / 'missing.toml')
        store.settings.servers = {'probe': Service(command='{python}', cwd=str(self.root),
            args=['-I', '-B', str(ROOT / 'tests/fixtures/stdio_probe.py'), '空 格 & 1', '', 'a"b'],
            env={'EXPLICIT': '测试 & 1'}, allowed_tools=['echo'], adapter='standard')}
        self.hub = Hub(store, 'https://example.invalid')
        self.b = self.hub.backends['probe']
        self.addAsyncCleanup(self.hub.close)
        self.engine = os.environ.get('DESKPIER_MCP_ENGINE', 'python')
        caller.set((False, self.b.local_token))

    def events(self):
        f = self.root / 'events'
        return f.read_text('utf-8').splitlines() if f.exists() else []

    async def test_stdio_launch_catalog_call_and_health(self):
        with patch.dict(os.environ, PRIVATE_PARENT='not-for-child'):
            await self.b.start()
        self.assertEqual(self.b.info()['mcp_engine'], self.engine)
        self.assertEqual(self.events()[1] == 'DeskPier', self.engine == 'go')
        self.assertEqual(list(self.b.tools), ['echo', 'blocked'])
        self.assertEqual([t.name for t in await self.b.list_tools()], ['echo'])
        self.assertTrue((await self.b.call('blocked', {})).isError)
        args = {'n': 9_007_199_254_740_993, 's': '🛠\n第二行'}
        result = await self.b.call('echo', args)
        self.assertEqual([c.type for c in result.content], ['text', 'image'])
        self.assertEqual(result.content[1].data, 'AQID')
        self.assertEqual(result.structuredContent, {'arguments': args, 'argv': ['空 格 & 1', '', 'a"b'],
                         'configured': True, 'isolated': True})
        failed = await self.b.call('echo', {'mode': 'error'})
        self.assertTrue(failed.isError)
        self.assertNotIn('PRIVATE_', str(failed) + str(self.hub.events))
        self.assertEqual((await self.b.action('call-list', {}))['rows'][0]['status'], 'interrupted')
        await self.b.session.send_ping()
        self.assertEqual(self.events()[2:], ['echo', 'echo', 'ping'])
        self.b.permissions(['blocked'])
        self.assertFalse((await self.b.call('blocked', {})).isError)
        await self.b.stop()
        self.assertIsNone(self.b.info()['mcp_engine'])
        self.assertEqual(self.b.state, 'stopped')

    async def test_idle_exit_revokes_without_next_call_or_ping(self):
        self.b.spec.env['MODE'] = 'idle-exit'
        await self.b.start()
        await self.b.action('public', {'confirm': ['echo']})
        await self.b.session.send_ping()
        (self.root / 'release').touch()
        await asyncio.wait_for(asyncio.shield(self.b.task), 6)
        self.assertIsNone(self.b.grant)
        self.assertEqual(self.b.state, 'error')
        self.assertEqual(self.events().count('started'), 1)
        self.assertEqual(self.events().count('ping'), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows script launchers')
    async def test_go_rejects_shell_launchers_before_start(self):
        for suffix in ('.CMD', '.bat', '.ps1'):
            script = self.root / ('launcher' + suffix)
            script.write_text('echo unexpected > executed', 'ascii')
            self.b.spec.command = str(script)
            with patch.dict(os.environ, DESKPIER_MCP_ENGINE='go'), patch('gateway.stdio.WORKER', script):
                with self.assertRaisesRegex(UserError, 'node.exe'):
                    await self.b.start()
            self.assertFalse((self.root / 'executed').exists())

    async def test_duplicate_never_publishes_partial_catalog(self):
        self.b.spec.env['MODE'] = 'duplicate'
        with self.assertRaises(UserError):
            await self.b.start()
        self.assertEqual(self.b.state, 'error')
        self.assertFalse(self.b.tools)
        self.assertEqual(self.events().count('started'), 1)

    async def test_child_exit_revokes_and_never_replays(self):
        await self.b.start()
        await self.b.action('public', {'confirm': ['echo']})
        self.assertIsNotNone(self.b.grant)
        result = await asyncio.wait_for(self.b.call('echo', {'mode': 'crash'}), 6)
        self.assertTrue(result.isError)
        await asyncio.wait_for(asyncio.shield(self.b.task), 6)
        self.assertIsNone(self.b.grant)
        self.assertIsNone(self.b.session)
        self.assertEqual(self.b.state, 'error')
        self.assertTrue((await self.b.call('echo', {})).isError)
        self.assertEqual(self.events().count('started'), 1)
        self.assertEqual(self.events().count('echo'), 1)
        await self.b.action('restart', {})
        self.assertIsNone(self.b.grant)
        self.assertFalse((await self.b.call('echo', {})).isError)
        self.assertEqual(self.events().count('started'), 2)
        self.assertEqual(self.events().count('echo'), 2)

    async def test_reenable_never_releases_old_results_or_queued_call(self):
        await self.b.start()
        running = asyncio.create_task(self.b.call('echo', {'mode': 'hold'}))
        try:
            async with asyncio.timeout(4):
                while 'echo' not in self.events():
                    await asyncio.sleep(.02)
            queued = asyncio.create_task(self.b.call('echo', {}))
            await asyncio.sleep(0)
            self.b.permissions([])
            self.b.permissions(['echo'])
        finally:
            (self.root / 'release').touch()
        for result in await asyncio.wait_for(asyncio.gather(running, queued), 5):
            self.assertTrue(result.isError)
            self.assertIsNone(result.structuredContent)
        self.assertEqual(self.events().count('echo'), 1)
        self.assertFalse((await self.b.call('echo', {})).isError)

    @unittest.skipUnless(os.name == 'nt', 'Windows process handle')
    async def test_stop_while_busy_reaps_child_and_discards_output(self):
        import win32api
        import win32con
        import win32event

        self.b.spec.env['MODE'] = 'stop-test'
        await self.b.start()
        pid = int((self.root / 'child.pid').read_text('ascii'))
        child = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        self.addCleanup(child.Close)
        task = asyncio.create_task(self.b.call('echo', {'mode': 'hold'}))
        try:
            async with asyncio.timeout(4):
                while 'echo' not in self.events():
                    await asyncio.sleep(.02)
            await asyncio.wait_for(self.b.stop(), 8)
            self.assertEqual(win32event.WaitForSingleObject(child, 1000), win32event.WAIT_OBJECT_0)
            result = await asyncio.wait_for(task, 2)
            self.assertTrue(result.isError)
            self.assertIsNone(result.structuredContent)
            self.assertEqual(self.events().count('echo'), 1)
        finally:
            (self.root / 'release').touch()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_no_fallback_on_missing_worker(self):
        with patch.dict(os.environ, DESKPIER_MCP_ENGINE='go'), patch('gateway.stdio.WORKER', self.root / 'missing.exe'):
            with self.assertRaisesRegex(UserError, 'Go'):
                await self.b.start()
        self.assertFalse(self.events())
