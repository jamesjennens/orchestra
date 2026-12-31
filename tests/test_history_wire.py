"""Exercise the actual double-encoded endpoint envelope across continuations."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).parent)]
import briefing
from test_briefing import PROJECT, TASK, rows, comment


@unittest.skipUnless(sys.platform == 'linux', 'POSIX endpoint')
class WireTests(unittest.TestCase):
    def setUp(self):
        import endpoint
        self.endpoint = endpoint
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rows = rows()
        direct = patch.object(briefing, '_direct_history_rows', return_value=self.rows)
        direct.start()
        self.addCleanup(direct.stop)

    def collect(self, cap, *opts):
        cursor = None
        result = []
        for step in range(100):
            argv = [TASK, '--json', *opts]
            if cursor:
                argv.extend(['--cursor', cursor])
            with patch.object(self.endpoint, 'WEB_HISTORY_BYTES', cap):
                kwargs = {}
                if hasattr(self.endpoint, '_history_wire_budget'):
                    kwargs['web_budget'] = self.endpoint._history_wire_budget(['notice\n'])
                stdout = briefing.execute(self.root, self.root, PROJECT, 'http/read',
                                          'history', argv, {}, None, web_limit=100, **kwargs)
                answer = self.endpoint._bounded_web_history(
                    dict(returncode=0, stdout=stdout, stderr='notice\n'))
                self.assertLessEqual(len((json.dumps(answer, ensure_ascii=False)+'\n').encode()), cap)
            page = json.loads(answer['stdout'])
            self.assertNotIn('web_history_too_large', page)
            self.assertTrue(page['entries'])
            result.extend(page['entries'])
            cursor = page['next_cursor']
            if not cursor:
                return result, step+1
        self.fail('cursor failed to make progress')

    def test_exact_fragments_after_each_wire_stop(self):
        self.rows[0]['comments'] = [comment(str(i), '漢😀"\\\n'*2000) for i in range(7)]
        for options in ([], ['--order', 'newest', '--kind', 'comment'], ['--whole']):
            with self.subTest(options=options):
                expected, _ = self.collect(8388608, *options)
                actual, count = self.collect(95000 if options == ['--whole'] else 12500, *options)
                self.assertGreater(count, 1)
                self.assertEqual(expected, actual)

    def test_one_piece_fits_inside_first_step(self):
        self.rows[0]['comments'] = [comment(str(i), '界'*100) for i in range(9)]
        expected, _ = self.collect(8388608)
        actual, count = self.collect(3600)
        self.assertGreater(count, 1)
        self.assertEqual(actual, expected)
