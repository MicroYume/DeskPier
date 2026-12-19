"""Isolated loopback regressions for resource stop/start availability."""
import os
import unittest

if __package__:
    from . import test_addresses as address_tests
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
else:
    import test_addresses as address_tests
    from test_workspace_draft_mcp import WorkspaceRpc, temporary


@unittest.skipUnless(os.name == 'nt', 'Windows workspaces + DPAPI')
class AddressAvailability(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    # Reuse helper functions without inheriting a TestCase that discovery would rerun.
    snapshot = address_tests.Addresses.snapshot
    change = address_tests.Addresses.change
    commit = address_tests.Addresses.commit
    fields = address_tests.Addresses.fields
    create = address_tests.Addresses.create

    async def test_primary_stop_pauses_only_primary_and_secondary_recovers(self):
        root = temporary(self)
        (root / 'hello.txt').write_bytes(b'second')
        other = (await self.api('add-folder', path=str(root)))['id']
        await self.api('tools', sid=other, allowed=['read_text'])
        await self.api('tools', allowed=['read_text'])
        first, a = await self.create(
            'primary-stop', workspaces=[self.sid, other], policy='auto'
        )
        second, b = await self.create(
            'secondary-stop', workspaces=[other, self.sid], policy='auto'
        )
        self.assertEqual((await self.call_at(a, 'list_workspaces'))['primary'], self.sid)
        self.assertEqual((await self.call_at(b, 'list_workspaces'))['primary'], other)

        await self.api('stop')

        rows = {item['id']: item for item in (await self.snapshot())['items']}
        self.assertEqual(rows[first]['phase'], 'paused')
        self.assertEqual(rows[second]['phase'], 'active')
        await self.rpc('tools/list', url=a, status=404)
        visible = await self.call_at(b, 'list_workspaces')
        self.assertEqual(visible['primary'], other)
        self.assertEqual([item['id'] for item in visible['workspaces']], [other])
        tools = {tool['name']: tool for tool in await self.list_at(b)}
        self.assertEqual(set(tools), {'list_workspaces', 'read_text'})
        self.assertEqual(
            tools['read_text']['inputSchema']['properties']['workspace']['enum'], [other]
        )
        self.assertIn(
            'error', await self.call_at(b, 'read_text', path='hello.txt', workspace=self.sid)
        )
        self.assertEqual((await self.call_at(b, 'read_text', path='hello.txt'))['text'], 'second')

        await self.api('start')

        visible = await self.call_at(b, 'list_workspaces')
        self.assertEqual(visible['primary'], other)
        self.assertEqual([item['id'] for item in visible['workspaces']], [other, self.sid])
        tools = {tool['name']: tool for tool in await self.list_at(b)}
        self.assertEqual(set(tools), {'list_workspaces', 'read_text'})
        self.assertEqual(
            tools['read_text']['inputSchema']['properties']['workspace']['enum'],
            [other, self.sid],
        )
        self.assertEqual((await self.call_at(b, 'read_text', path='hello.txt'))['text'], 'second')
        self.assertEqual(
            (await self.call_at(b, 'read_text', path='hello.txt', workspace=self.sid))['text'],
            'hello\r\n',
        )
        rows = {item['id']: item for item in (await self.snapshot())['items']}
        self.assertEqual(rows[first]['phase'], 'paused')
        self.assertEqual(rows[second]['phase'], 'active')
        await self.rpc('tools/list', url=a, status=404)

    async def test_stdio_stop_shrinks_combined_and_pure_addresses(self):
        await self.api('tools', allowed=['read_text'])
        await self.api('start', sid='demo')
        combined_id, combined = await self.create(
            'combined-mcp', services=['demo'], policy='auto'
        )
        pure_id, pure = await self.create(
            'pure-mcp', workspaces=[], services=['demo'], policy='auto'
        )
        before_combined = [tool['name'] for tool in await self.list_at(combined)]
        before_pure = [tool['name'] for tool in await self.list_at(pure)]
        courses = next(name for name in before_pure if 'get_courses' in name)
        self.assertNotIn('error', await self.call_at(pure, courses))

        await self.api('stop', sid='demo')

        rows = {item['id']: item for item in (await self.snapshot())['items']}
        self.assertEqual(rows[combined_id]['phase'], 'active')
        self.assertEqual(rows[pure_id]['phase'], 'active')
        remaining = [tool['name'] for tool in await self.list_at(combined)]
        self.assertEqual(set(remaining), {'list_workspaces', 'read_text'})
        self.assertNotIn(courses, remaining)
        self.assertIn('error', await self.call_at(combined, courses))
        self.assertEqual(
            (await self.call_at(combined, 'read_text', path='hello.txt'))['text'], 'hello\r\n'
        )
        self.assertEqual(await self.list_at(pure), [])
        self.assertIn('error', await self.call_at(pure, courses))

        await self.api('start', sid='demo')

        self.assertEqual([tool['name'] for tool in await self.list_at(combined)], before_combined)
        self.assertEqual([tool['name'] for tool in await self.list_at(pure)], before_pure)
        self.assertNotIn('error', await self.call_at(combined, courses))
        self.assertEqual(
            (await self.call_at(combined, 'read_text', path='hello.txt'))['text'], 'hello\r\n'
        )


if __name__ == '__main__':
    unittest.main()
