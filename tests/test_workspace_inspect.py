import os
import tempfile
import unittest
from pathlib import Path

from gateway.config import UserError
from gateway.workspace.storage import Tree, handle


@unittest.skipUnless(os.name == 'nt', 'Windows workspace')
class InspectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='desk-inspect-')))
        self.log = self.root / 'service.log'

    def test_live_handle_does_not_relax_normal_snapshots(self):
        with self.log.open('ab') as writer, Tree(str(self.root)) as tree:
            writer.write(b'busy\n')
            writer.flush()
            with self.assertRaises(UserError):
                tree.snapshot(self.log.name)
            with handle(tree.locate(self.log.name), read=True, live=True) as item:
                self.assertEqual(item[2], 5)

    def read(self, **kwargs):
        from gateway.workspace.inspection import read_log
        with Tree(str(self.root)) as tree:
            return read_log(tree, {'path': self.log.name, **kwargs})

    def test_multibyte_tail_and_previous_pages_on_live_log(self):
        self.log.write_bytes(('启动📋\r\n' * 60000 + '一\r\n\r\n二\n三').encode())
        with self.log.open('ab') as writer:
            last = self.read(lines=3)
            self.assertEqual(last['lines'], ['', '二', '三'])
            self.assertLessEqual(last['scanned_bytes'], 512 * 1024)
            writer.write(b'\nnew\n')
            writer.flush()
            page = self.read(before=last['next_before'], lines=2)
            self.assertEqual(page['lines'], ['启动📋', '一'])
            self.assertLess(page['next_before'], last['next_before'])
            self.assertEqual(self.read(lines=2)['lines'], ['三', 'new'])

    def test_error_context_and_missing_match_paging(self):
        self.log.write_bytes(('ERROR older\n例子\nError 最新\n细节\n' + '普通\n' * 100000).encode())
        first = self.read(query='error', context=1)
        self.assertEqual(first['lines'], [])
        self.assertGreater(first['next_before'], 0)
        second = self.read(query='ERROR', context=1, before=first['next_before'])
        self.assertEqual(second['lines'], ['例子', 'Error 最新', '细节'])
        self.assertEqual(second['match_index'], 1)
        older = self.read(query='error', context=0, before=second['next_before'])
        self.assertEqual(older['lines'], ['ERROR older'])
        self.assertIsNone(older['next_before'])

    def test_query_overlap_covers_multibyte_case_and_never_repeats_a_hit(self):
        needle = '错误error'
        prefix = '甲' * 250000
        suffix = '后' * ((512 * 1024 - 2) // 3)
        self.log.write_text(prefix + needle + suffix, encoding='utf-8')

        first = self.read(query='错误ERROR')
        self.assertEqual(first['lines'], [])
        self.assertGreater(first['next_before'], 0)
        self.assertLessEqual(first['scanned_bytes'], 512 * 1024)

        second = self.read(query='错误ERROR', before=first['next_before'])
        self.assertIn(needle, second['lines'][0])
        self.assertEqual(second['match_index'], 0)
        self.assertLess(second['next_before'], first['next_before'])
        self.assertLessEqual(second['scanned_bytes'], 512 * 1024)

        third = self.read(query='错误ERROR', before=second['next_before'])
        self.assertEqual(third['lines'], [])
        self.assertNotEqual(third['next_before'], second['next_before'])
        self.assertLessEqual(third['scanned_bytes'], 512 * 1024)

    def test_query_overlap_also_covers_an_ordinary_newline_log(self):
        needle = 'AbC错误'
        suffix_length = 512 * 1024 + 2 - len(needle.encode('utf-8'))
        suffix = 'newer\n' * (suffix_length // 6) + 'x' * (suffix_length % 6)
        self.log.write_text('old\n' * 200000 + needle + '\n' + suffix, encoding='utf-8')

        first = self.read(query='abc错误', context=1)
        self.assertEqual(first['lines'], [])
        second = self.read(query='abc错误', context=1, before=first['next_before'])
        self.assertEqual(second['lines'], ['old', needle, 'newer'])
        self.assertEqual(second['match_index'], 1)
        self.assertLess(second['next_before'], first['next_before'])
        third = self.read(query='abc错误', context=1, before=second['next_before'])
        self.assertEqual(third['lines'], [])

    def test_clipped_following_line_marks_the_result(self):
        self.log.write_text('ERROR short\n' + '后' * 5000 + '\nordinary\n', encoding='utf-8')
        hit = self.read(query='error', context=1)
        self.assertEqual(hit['lines'], ['ERROR short', '后' * 4096])
        self.assertEqual(hit['match_index'], 0)
        self.assertTrue(hit['clipped'])

    def test_empty_huge_binary_and_stale_cursor(self):
        self.log.touch()
        self.assertEqual(self.read()['lines'], [])
        self.assertIsNone(self.read()['next_before'])
        with self.assertRaises(UserError):
            self.read(before=5)
        self.log.write_bytes(('汉' * 250000 + '出错' + '字' * 30000).encode())
        hit = self.read(query='出错')
        self.assertIn('出错', hit['lines'][0])
        self.assertTrue(hit['clipped'])
        self.assertLessEqual(len(hit['lines'][0]), 4096)
        self.assertGreater(hit['next_before'], 0)
        for raw in (b'ignored\0binary', b'\xffbroken'):
            self.log.write_bytes(raw)
            with self.assertRaises(UserError):
                self.read()

    def test_live_reader_keeps_path_boundaries(self):
        self.log.write_text('hidden')
        (self.root / '.mcpignore').write_text('service.log')
        for path in ('.', self.log.name, '.env', '../service.log', str(self.log), '.mcpignore'):
            with self.assertRaises(UserError):
                self.read(path=path)
        os.link(self.log, self.root / 'alias.log')
        with self.assertRaises(UserError):
            self.read(path='alias.log')
