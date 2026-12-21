"""Isolated loopback regressions for address startup and permission lifecycles."""
import os
import unittest
from unittest.mock import patch

if __package__:
    from . import test_addresses as address_tests
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
else:
    import test_addresses as address_tests
    from test_workspace_draft_mcp import WorkspaceRpc, temporary


@unittest.skipUnless(os.name == 'nt', 'Windows workspaces + DPAPI')
class AddressLifecycle(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    # Reuse helpers without inheriting a TestCase that discovery would rerun.
    snapshot = address_tests.Addresses.snapshot
    change = address_tests.Addresses.change
    commit = address_tests.Addresses.commit
    fields = address_tests.Addresses.fields
    create = address_tests.Addresses.create

    async def test_existing_auto_address_preserves_manual_autostart_choice(self):
        other = (await self.api('add-folder', path=str(temporary(self))))['id']
        await self.api('tools', allowed=['read_text'])
        await self.api('tools', sid=other, allowed=['read_text'])
        uid, url = await self.create(
            'existing-auto', workspaces=[self.sid, other], policy='auto'
        )
        self.assertTrue(self.backend.spec.enabled)
        self.assertTrue(self.hub.backends[other].spec.enabled)
        for sid in (self.sid, other):
            await self.api('autostart', sid=sid, enabled=False)

        await self.commit('edit', uid, **self.fields(
            'existing-auto', name='仅改名', workspaces=[self.sid, other], policy='auto'
        ))
        self.assertFalse(self.backend.spec.enabled)
        self.assertFalse(self.hub.backends[other].spec.enabled)

        await self.change('pause', uid)
        await self.commit('resume', uid)
        self.assertFalse(self.backend.spec.enabled)
        self.assertFalse(self.hub.backends[other].spec.enabled)

        await self.commit('edit', uid, **self.fields(
            'existing-auto', workspaces=[other, self.sid], policy='auto'
        ))
        self.assertFalse(self.backend.spec.enabled)
        self.assertFalse(self.hub.backends[other].spec.enabled)
        self.assertEqual((await self.call_at(url, 'list_workspaces'))['primary'], other)

    async def test_auto_edit_enables_only_newly_authorized_resource(self):
        await self.api('tools', allowed=['read_text'])
        uid, _ = await self.create('new-resource', policy='auto')
        await self.api('autostart', enabled=False)
        other = (await self.api('add-folder', path=str(temporary(self))))['id']
        await self.api('tools', sid=other, allowed=['read_text'])
        self.assertFalse(self.hub.backends[other].spec.enabled)

        review = await self.change('edit', uid, **self.fields(
            'new-resource', workspaces=[self.sid, other], policy='auto'
        ))
        self.assertEqual(review['policy'], 'auto')
        await self.change('confirm', ticket=review['ticket'], acknowledge=True)

        self.assertFalse(self.backend.spec.enabled)
        self.assertTrue(self.hub.backends[other].spec.enabled)

    async def test_paused_auto_edit_matches_preview_and_does_not_resume(self):
        await self.api('tools', allowed=['read_text'])
        uid, url = await self.create('paused-auto', policy='auto')
        await self.change('pause', uid)
        await self.api('autostart', enabled=False)
        other = (await self.api('add-folder', path=str(temporary(self))))['id']
        await self.api('tools', sid=other, allowed=['read_text'])
        review = await self.change('edit', uid, **self.fields(
            'paused-auto', workspaces=[self.sid, other], policy='auto'
        ))
        self.assertTrue(review['paused'])
        self.assertEqual(review['startup'], [self.hub.backends[other].spec.title or other])
        await self.change('confirm', ticket=review['ticket'], acknowledge=True)
        self.assertFalse(self.backend.spec.enabled)
        self.assertTrue(self.hub.backends[other].spec.enabled)
        await self.rpc('tools/list', url=url, status=404)
        await self.commit('resume', uid)
        self.assertFalse(self.backend.spec.enabled)
        self.assertTrue(self.hub.backends[other].spec.enabled)

    async def test_manual_to_auto_enables_reviewed_resource(self):
        await self.api('tools', allowed=['read_text'])
        uid, _ = await self.create('manual-to-auto')
        self.assertFalse(self.backend.spec.enabled)

        await self.commit('edit', uid, **self.fields('manual-to-auto', policy='auto'))

        self.assertTrue(self.backend.spec.enabled)

    async def test_equivalent_permissions_preserve_routes_grants_and_progress(self):
        await self.api('tools', allowed=['read_text', 'write_text', 'task_checkpoint'])
        uid, url = await self.create('idempotent', policy='auto')
        await self.api('public', confirm=self.backend.allowed())
        await self.call_at(url, 'task_checkpoint', expected_revision=0, note='keep')
        route = self.hub.addresses.active[uid]
        grant = self.backend.grant
        tools_revision = self.backend.tools_revision
        addresses_revision = self.hub.addresses.revision
        workspace_epoch = self.backend.workspace.epoch

        # Reordering, duplication and the implied polling permission normalize to no change.
        with patch.object(self.store, 'save', wraps=self.store.save) as save:
            await self.api('tools', allowed=[
                'task_checkpoint', 'read_text', 'write_text', 'read_text', 'request_status'
            ])
            self.assertEqual(save.call_count, 0)
        self.assertIs(self.hub.addresses.active.get(uid), route)
        self.assertIs(self.backend.grant, grant)
        self.assertEqual(self.backend.tools_revision, tools_revision)
        self.assertEqual(self.hub.addresses.revision, addresses_revision)
        self.assertEqual(self.backend.workspace.epoch, workspace_epoch)
        self.assertEqual((await self.call_at(url, 'task_checkpoint'))['note'], 'keep')

        await self.api('tools', allowed=['read_text'])
        self.assertNotIn(uid, self.hub.addresses.active)
        self.assertIsNone(self.backend.grant)
        self.assertNotEqual(self.backend.tools_revision, tools_revision)
        await self.rpc('tools/list', url=url, status=404)

    async def test_renamed_auto_address_on_actual_cold_start(self):
        """Only serve() may start services and restore addresses here, not the test."""
        import asyncio
        from urllib.parse import urlsplit
        from gateway.config import Store
        from gateway.runtime import Hub
        from gateway.server import bind, serve

        await self.api('start', sid='demo')
        await self.api('tools', sid='demo', allowed=['echo'])
        await self.api('tools', allowed=['read_text'])
        fields = self.fields('cold-start', policy='auto', services=['demo'])
        item = await self.commit('create', **fields)
        uid = item['id']
        path = urlsplit((await self.change('copy', uid))['value']).path
        await self.api('autostart', sid='demo', enabled=False)
        fields['name'] = '改名后'
        review = await self.change('edit', uid, **fields)
        self.assertEqual(review['startup'], [])
        await self.change('confirm', ticket=review['ticket'], acknowledge=True)
        self.hub.shutdown.set()
        await asyncio.wait_for(self.task, 20)
        saved = Store(self.store.path)
        self.assertFalse(saved.settings.servers['demo'].enabled)
        cold = Hub(saved, self.hub.base)
        socks = [bind(0) for _ in range(3)]
        url = f'http://127.0.0.1:{socks[2].getsockname()[1]}' + path
        ready = asyncio.Event()
        task = asyncio.create_task(serve(cold, socks, ready.set))
        try:
            await asyncio.wait_for(ready.wait(), 6)
            for _ in range(120):
                if uid in cold.addresses.active:
                    break
                await asyncio.sleep(.05)
            self.assertEqual({t['name'] for t in await self.list_at(url)}, {'list_workspaces', 'read_text'})
            self.assertEqual(cold.backends['demo'].run_epoch, 0)
            self.assertNotEqual(cold.backends['demo'].state, 'running')
        finally:
            cold.shutdown.set()
            await asyncio.wait_for(task, 20)


if __name__ == '__main__':
    unittest.main()
