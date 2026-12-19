"""Authorization races and rollback for the shared gateway, no network or subprocess."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mcp import types

from gateway.config import Service, Store, UserError
from gateway.library import alias
from gateway.runtime import Hub, caller


class LibraryGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='shared-guards-')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / 'servers.json', root / 'config.toml')
        self.store.settings.servers['group'] = Service(aggregate=True, adapter='standard')
        self.store.settings.library.enabled = ['mcp:demo']
        self.hub = Hub(self.store, 'https://group.example.test')
        self.group = self.hub.backends['group']
        self.leaf = self.hub.backends['demo']
        self.leaf.tools = {'echo': types.Tool(name='echo', inputSchema={'type':'object'})}
        self.leaf.spec.allowed_tools = ['echo']
        self.group.state = self.leaf.state = 'running'
        self.leaf.session = AsyncMock()
        self.key = self.group.allowed()[0]
        self.lib = self.hub.library
        self.group.open_route({'confirm': [self.key]})

    async def update(self, action='set', **params):
        return await self.lib.update({'action':action,'revision':self.lib.revision, **params})

    async def call(self, name=None):
        ctx = caller.set((False, self.group.local_token))
        try:
            return await asyncio.wait_for(self.group.call(name or self.key, {}), 3)
        finally:
            caller.reset(ctx)

    async def test_cannot_inherit_permission_while_queued_on_either_lock(self):
        for lock in (self.group.serial, self.leaf.serial):
            async with lock:
                waiting = asyncio.create_task(self.call())
                async with asyncio.timeout(2):
                    while not lock._waiters:
                        await asyncio.sleep(0)
                await self.update(key='mcp:demo', mode='off')
                await self.update(key='mcp:demo', mode='on')
            self.assertTrue((await waiting).isError)
            self.assertIsNone(self.group.grant)
        self.leaf.session.call_tool.assert_not_awaited()

    async def test_dropped_permission_during_forward_discards_output_across_reenable(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await resume.wait()
            return types.CallToolResult(content=[types.TextContent(type='text', text='PRIVATE_LATE')])

        self.leaf.session.call_tool.side_effect = delayed
        task = asyncio.create_task(self.call())
        await asyncio.wait_for(started.wait(), 2)
        await self.leaf.action('tools', {'allowed': []})
        await self.leaf.action('tools', {'allowed': ['echo']})
        resume.set()
        result = await task
        self.assertTrue(result.isError)
        self.assertIsNone(self.group.grant)
        self.assertNotIn('PRIVATE_LATE', str(result))
        for backend in [self.leaf, self.group]:
            self.assertEqual(backend.calls.snapshot()['rows'][0]['status'], 'revoked')

    async def test_failed_save_and_locked_change_keep_policy_and_grant(self):
        old = (self.lib.snapshot(), self.group.grant, self.group.library_epoch)
        with patch.object(self.store, 'save', side_effect=OSError), self.assertRaises(OSError):
            await self.update(key='mcp:demo', mode='off')
        async with self.group.change:
            with self.assertRaises(UserError):
                await self.update(key='mcp:demo', mode='off')
        self.assertEqual(old, (self.lib.snapshot(), self.group.grant, self.group.library_epoch))
        self.assertEqual(self.group.allowed(), [self.key])

    async def test_aggregate_has_no_recursive_or_direct_tool_permissions(self):
        with self.assertRaises(UserError):
            await self.update(key='mcp:group', mode='on')
        with self.assertRaises(UserError):
            await self.group.action('tools', {'allowed':[]})
        self.assertTrue((await self.call('echo')).isError)
        self.leaf.session.call_tool.assert_not_awaited()
        self.assertEqual(self.leaf.allowed(), ['echo'])
        first, second = [alias('test', 'x'*256 + c) for c in 'AB']
        self.assertTrue(first != second and len(first) == len(second) == 64)

    async def test_skill_reimport_never_restores_old_permission_or_confirmation(self):
        def skill(name):
            return f'---\nname: {name}\ndescription: test\n---\nPRIVATE_{name}'
        await self.update('import', text=skill('one'))
        await self.update(key='skill:one', mode='on')
        previous = {'confirm':self.group.allowed(), 'extension_revision': self.group.library_epoch}
        self.group.open_route(previous)
        await self.update('import', text=skill('other'))
        self.assertIsNotNone(self.group.grant)
        await self.update(key='skill:other', mode='on')
        self.assertIsNone(self.group.grant)
        self.assertEqual(previous['confirm'], self.group.allowed())
        with self.assertRaises(UserError):
            self.group.open_route(previous)
        self.group.open_route({'confirm': self.group.allowed(), 'extension_revision': self.group.library_epoch})
        with self.assertRaises(UserError):
            await self.group.action('workspace-link', previous)
        self.assertIsNone(self.group.grant.workspace_link)
        await self.update('remove', key='skill:one')
        await self.update('import',text=skill('one'))
        self.assertNotIn('one', self.lib.skills(self.group))
        self.assertIn('other', self.lib.skills(self.group))

    async def test_removed_source_does_not_leak_permissions_to_same_id(self):
        self.leaf.spec.command = None
        self.leaf.spec.sealed = 'synthetic'
        self.leaf.state = 'stopped'
        self.lib.source_changed(self.leaf)
        await self.leaf.action('remove', {})
        self.assertIsNone(self.group.grant)
        self.store.insert('demo', Service(command='synthetic',allowed_tools=['echo']))
        replacement = self.hub.register('demo')
        replacement.state, replacement.tools = 'running', self.leaf.tools
        self.assertNotIn('mcp:demo',self.lib.selection(self.group))
        self.assertEqual(self.group.allowed(), [])
        self.assertEqual(Store(self.store.path).settings.library.enabled, [])
