"""Real private scan pipes, compared with the Python engine on the same safe handles."""
import asyncio
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from gateway.config import UserError
from gateway.workspace.inspection import WINDOW, read_log
from gateway.workspace.storage import Tree

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
else:
    from test_workspace_draft_mcp import WorkspaceRpc, temporary

native = unittest.skipUnless(os.name == 'nt' and os.getenv('DESKPIER_MCP_ENGINE') == 'go', 'Windows Go scan')


@native
class ScanRPC(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    async def test_authorized_bytes_only_and_reuse(self):
        issued, url, _ = await self.issue(mode='standard', tools=['search_text', 'read_log'])
        outside = temporary(self)
        (outside / 'live.log').write_bytes(b'tick\n' * 60000 + b'ERROR external\n')
        await self.api('attach-logs', nonce=issued['nonce'], path=str(outside))
        (self.root / '.mcpignore').write_text('hidden.txt')
        for name in ['hidden.txt', '.env.local', 'private.key']:
            (self.root / name).write_bytes(b'PRIVATE ERROR\n' * 10000)
        (self.root / 'ok.txt').write_bytes(b'tick\n' * 15000 + '例 ERROR two'.encode())
        with patch('gateway.workspace.inspection._rows', side_effect=AssertionError('Python log reader')):
            result = await self.call_at(url, 'read_log', path='live.log', query='error', scope='logs', context=0)
        self.assertEqual(result.get('lines'), ['ERROR external'])
        worker = self.hub.scanner
        child = worker.process
        self.assertIsNone(child.poll())
        with patch.object(worker, 'search', wraps=worker.search) as search:
            result = await self.call_at(url, 'search_text', query='error')
        self.assertEqual(result, {'items': [{'line': 15001, 'path': 'ok.txt', 'text': '例 ERROR two'}], 'truncated': False})
        self.assertTrue(search.called)
        self.assertNotIn('PRIVATE', str(search.call_args_list))
        self.assertNotIn(str(self.root), str(search.call_args_list))
        self.assertIs(child, worker.process)
        await self.api('detach-logs', nonce=issued['nonce'])
        self.assertIn('error', await self.call_at(url, 'read_log', scope='logs', path='live.log'))
        self.hub.shutdown.set()
        await asyncio.wait_for(asyncio.shield(self.task), 10)
        self.assertEqual(child.poll(), 0)

    async def test_revocation_during_scan_discards_results(self):
        issued, url, _ = await self.issue(mode='standard', tools=['read_log'])
        (self.root / 'app.log').write_bytes(b'row\n' * 40000 + b'ERROR PRIVATE\n')
        entered, release = threading.Event(), threading.Event()
        scan = self.hub.scanner.page

        def delayed(*args, **kwargs):
            response = scan(*args, **kwargs)
            entered.set()
            release.wait(4)
            return response

        with patch.object(self.hub.scanner, 'page', side_effect=delayed):
            call = asyncio.create_task(self.call_at(url, 'read_log', path='app.log', query='error'))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                await self.api('workspace-revoke', nonce=issued['nonce'])
            finally:
                release.set()
            response = await call
        self.assertIn('error', response)
        self.assertNotIn('PRIVATE', str(response))


@native
class ScanTests(unittest.TestCase):
    def setUp(self):
        from gateway.workspace.go_scan import Scanner
        self.reader = Scanner()
        self.addCleanup(self.reader.close)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='desk-scan-')))

    def compare(self, name, **args):
        def run(scanner):
            with Tree(str(self.root)) as tree:
                tree.scanner = scanner
                try:
                    return read_log(tree, args) if name == 'read_log' else tree.query(name, args)
                except UserError as exc:
                    return str(exc)
        expected, result = run(None), run(self.reader)
        self.assertEqual(result, expected, args)
        return result

    def test_paging_and_invalid_data(self):
        log = self.root / 'a.log'
        marker = '错AbC💡'.encode()
        for split in range(1, len(marker)):
            log.write_bytes(b'older\r\n' * 90000 + marker + b'\n' + b'x' * (WINDOW - len(marker) + split - 1))
            cursor = None
            for page in range(3):
                kw = {'before': cursor} if cursor else {}
                result = self.compare('read_log', path='a.log', query='错aBc💡', context=2, **kw)
                self.assertEqual(result['match_index'] is not None, page == 1)
                cursor = result['next_before']
                if not cursor:
                    break
        for raw in [b'', b'\0', b'\xff', b'\xef\xbb\xbfhello\r\n\n', b'\x80' * WINDOW,
                    ('😀' * 30000 + 'ERROR\r\n' + '长' * 12000 + '\n' + 'data\n' * 100).encode(),
                    ('İıſß Σς\n' + 'note\n' * 20000).encode()]:
            log.write_bytes(raw)
            for options in [{'lines': 200}, {'query': 'error'}, {'query': 'i'}, {'query': 'hello'}]:
                self.compare('read_log', path='a.log', **options)

    def test_search_unicode_line_breaks_and_limits(self):
        sample = self.root / 'a.txt'
        breaks = '\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029'
        text = 'prefix\n' * 10500 + ''.join('a🌼中文ERROR' + b for b in breaks) + '🙂' * 190 + 'eRRor' + '后' * 600
        for suffix, query in [('', 'ERROR'), ('\r\nStraße', 'STRASSE'), ('\nİıKΣ', 'i̇ıkσ'), ('\nerror' * 110, 'error')]:
            sample.write_bytes((text + suffix).encode())
            self.compare('search_text', query=query)
        self.assertTrue(self.compare('search_text', query='error')['truncated'])
        for invalid in [b'\0', b'\xff', b'x' * 262145]:
            sample.write_bytes(text.encode() + invalid)
            self.assertEqual(self.compare('search_text', query='error')['items'], [])

    def test_small_files_skip_pipe_and_match_cap(self):
        sample = self.root / 'a.log'
        sample.write_bytes(b'x\n' * 200)
        self.assertTrue(self.compare('search_text', query='x')['truncated'])
        self.assertEqual(self.compare('read_log', path='a.log', lines=1)['lines'], ['x'])
        self.assertIsNone(self.reader.process)
        sample.write_bytes(b'x\n' * 65536)
        with patch.object(self.reader, 'search', wraps=self.reader.search) as search:
            found = self.compare('search_text', query='x')
        self.assertEqual(len(found['items']), 100)
        self.assertTrue(found['truncated'])
        self.assertEqual(search.call_count, 1)

    def test_search_byte_budget_before_scan(self):
        for i in range(33):
            (self.root / f'part-{i}.txt').write_bytes(b'x' * (256 * 1024))
        with Tree(str(self.root)) as tree:
            tree.scanner = self.reader
            self.assertEqual(tree.query('search_text', {'query': 'missing'}), {'items': [], 'truncated': True})
            self.assertEqual(self.reader._seq, 32)

    def test_bad_log_page_is_never_returned(self):
        from gateway.workspace import go_scan
        source = self.root / 'app.log'
        source.write_bytes(b'line\n' * 8000)
        normal = {'lines': ['secret'], 'next': 5, 'clipped': False, 'match_index': 0}
        with Tree(str(self.root)) as tree:
            tree.scanner = self.reader
            for changes in [{'next': 40000}, {'next': -1}, {'lines': ['x' * 4097]}, {'match_index': True},
                            {'match_index': None}, {'lines': ['x'] * 4}, {'token': 'private'}]:
                reply = {'id': 1, 'status': 'ok', 'page': {**normal, **changes}}
                with self.subTest(fields=changes.keys()), patch.object(go_scan, '_exchange', return_value=reply):
                    with self.assertRaisesRegex(UserError, go_scan.ERROR):
                        read_log(tree, {'path': 'app.log', 'query': 'secret', 'context': 1})
                    self.assertIsNone(self.reader.process)

    def test_stalled_pipe_and_bad_reply_kill_only_the_broken_worker(self):
        from gateway.workspace import go_scan
        payload = b'row\n' * 30000 + b'ERROR\n'
        self.reader.search(payload, 'error', 1)
        original = self.reader.process

        def blocked(proc, header, raw):
            return proc.stdout.read(1)  # no request sent; only exit can unblock this

        with patch.object(go_scan, '_exchange', side_effect=blocked) as exchange, patch.object(go_scan, 'TIMEOUT', .2):
            with self.assertRaisesRegex(UserError, go_scan.ERROR):
                self.reader.search(payload, 'error', 1)
            self.assertEqual(exchange.call_count, 1)
        self.assertIsNotNone(original.poll())
        self.assertIsNone(self.reader.process)
        for bad in [{'id': 2, 'status': 'ok', 'hits': []},
                    {'id': 1, 'status': 'ok', 'hits': [{'line': 1, 'text': 'private', 'path': 'other'}]},
                    {'id': 1, 'status': 'ok', 'hits': [{'line': False, 'text': 'private'}]}]:
            with patch.object(go_scan, '_exchange', return_value=bad), self.assertRaisesRegex(UserError, go_scan.ERROR):
                self.reader.search(payload, 'error', 1)
            self.assertIsNone(self.reader.process)
        self.assertEqual(self.reader.search(payload, 'error', 1), [{'line': 30001, 'text': 'ERROR'}])
        self.reader.close()
        with self.assertRaisesRegex(UserError, go_scan.ERROR):
            self.reader.search(payload, 'error', 1)
        self.assertIsNone(self.reader.process)

    def test_concurrent_workspaces_do_not_share_results(self):
        def task(n):
            body = (b'x\n' * 40000) + f'ERROR case{n}'.encode()
            return self.reader.search(body, 'error', 100)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(task, range(32)))
        for n, hits in enumerate(results):
            self.assertEqual(hits, [{'line': 40001, 'text': f'ERROR case{n}'}])

    def test_missing_worker_is_not_an_empty_search(self):
        from gateway.workspace import go_scan
        (self.root / 'a.txt').write_bytes(b'secret\n' * 30000)
        with patch.object(go_scan, 'RUNNER', self.root / 'missing-private.exe'), Tree(str(self.root)) as tree:
            tree.scanner = self.reader
            with self.assertRaises(UserError) as caught:
                tree.query('search_text', {'query': 'secret'})
            self.assertNotIn('private', str(caught.exception))
        self.assertIsNone(self.reader.process)
