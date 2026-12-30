"""The service may collect canonical pages together without changing a fragment."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing as b
import http_service as web
from test_briefing import PROJECT, TASK, comment, rows, save_cp


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.rows = rows()
        self.backend = object.__new__(web.EndpointBackend)
        self.backend.actor_namespace = 'http'
        self.backend._endpoint = self.endpoint
        self.calls = []
        self.support = True
        direct = patch.object(b, '_direct_history_rows', side_effect=lambda *args: self.rows)
        direct.start()
        self.addCleanup(direct.stop)

    def endpoint(self, action, project, actor, argv, extra=None, **kwargs):
        self.calls.append((argv, extra))
        limit = extra.get('web_history_limit') if self.support and extra else None
        stdout = b.execute(self.path, self.path, project, actor, action, argv, {}, None, web_limit=limit)
        return dict(stdout=stdout, stderr='', returncode=0)

    def read(self, limit=20, offset=0, **kwargs):
        self.calls.clear()
        return self.backend.task_history(PROJECT, TASK, limit, offset, **kwargs)

    def compare(self, *args, **kwargs):
        self.support = False
        old = self.read(*args, **kwargs)
        self.assertTrue(all(extra is None for _, extra in self.calls[1:]))
        self.support = True
        new = self.read(*args, **kwargs)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.dumps(new, ensure_ascii=False), json.dumps(old, ensure_ascii=False))
        return new

    def test_large_comments_old_cursor_and_one_verified_read(self):
        self.rows[0]['comments'] = [comment(i, 'x'*17000) for i in range(22)]
        self.support = False
        first = self.read(order='newest')
        self.assertEqual(len(self.calls), 85)
        self.assertEqual(len(first['items']), 100)
        self.support = True
        with patch.object(b, 'activity_cursor', wraps=b.activity_cursor) as activity:
            self.assertEqual(first, self.read(order='newest'))
            self.assertEqual(len(self.calls), 1)
            activity.assert_called_once()
        args = dict(canonical=first['canonical_cursor'], order='newest')
        self.support = False
        tail = self.read(**args)
        self.support = True
        with patch.object(b, '_read_history_snapshot', wraps=b._read_history_snapshot) as load, \
                patch.object(b, 'content_hash', wraps=b.content_hash) as hashed:
            self.assertEqual(tail, self.read(**args))
            self.assertEqual(len(self.calls), 1)
            load.assert_called_once()
            self.assertEqual(sum('entry_digests' in c.args[0] for c in hashed.call_args_list), 1)
        file, = (self.path / '.history-snapshots').glob('*.json')
        file.write_text(file.read_text().replace('xxxx', 'yyyy', 1))
        with self.assertRaisesRegex(ValueError, 'integrity mismatch'):
            self.read(**args)

    def test_whole_budget_over_limit_and_resume(self):
        self.rows[0]['comments'] = [comment('%03d' % i, 'x'*24000) for i in range(30)]
        page = self.compare(100, whole=True)
        self.assertTrue(page['canonical_cursor'])
        self.compare(100, whole=True, canonical=page['canonical_cursor'])
        self.rows[0]['comments'] = [comment('%03d' % i, 'tiny') for i in range(20)]
        self.rows[0]['comments'].extend([comment('900', 'x'*65537), comment('901')])
        page = self.compare(100, whole=True)
        self.assertEqual(len(page['items']), 20)
        refused = self.compare(100, whole=True, canonical=page['canonical_cursor'])
        self.assertTrue(refused['over_limit'])
        self.assertTrue(refused['over_limit_entry']['skip_cursor'])

    def test_filters_unicode_recent_offset_and_checkpoints(self):
        save_cp(self.rows, 'cp')
        self.rows[0]['comments'].extend(comment('z%02d' % i, '漢😀"\\\n'*45) for i in range(48))
        for opts in (dict(order='oldest', kind='comment'), dict(recent=True),
                     dict(order='newest', since='2025-01-01T00:00:00Z'),
                     dict(since_checkpoint=True), dict(since_my_checkpoint=True, my_actor='alice/session'),
                     dict(kind='event'), dict(whole=True, order='newest')):
            with self.subTest(opts=opts):
                self.compare(33, 2, **opts)

    def test_legacy_500_step_stop_is_one_call_and_keeps_the_next_fragment(self):
        self.rows[0]['comments'] = [comment('long', 'a'*2000013)]
        first = self.read(1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(first['items']), 500)
        self.assertTrue(first['items'][-1]['continued'])
        tail = self.read(1, canonical=first['canonical_cursor'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(tail['items'][0]['body_offset'], 2000000)
        self.assertEqual(tail['items'][0]['body'], 'a'*13)
        self.assertIsNone(tail['canonical_cursor'])

    def test_previous_positional_arguments_and_keyword_only_collection(self):
        args = (self.path, self.path, PROJECT, 'reader', 'history', [TASK, '--json'], {}, None,
                None, None, True, None, None, None, None, None, None, None, None, None)
        self.assertNotIn('web_history', json.loads(b.execute(*args)))
        self.assertTrue(json.loads(b.execute(*args, web_limit=1))['web_history'])
        with self.assertRaises(TypeError):
            b.execute(*args, 1)

    def test_cli_uses_one_canonical_body_budget(self):
        self.rows[0]['comments'] = [comment('1', 'a'*9000)]
        first = json.loads(self.endpoint('history', PROJECT, 'http/read', [TASK, '--json'])['stdout'])
        self.assertNotIn('web_history', first)
        self.assertEqual(len(first['entries'][0]['body']), 4000)
        self.assertTrue(first['entries'][0]['continued'])
        self.assertEqual(b.untoken(first['next_cursor'])['offset'], 4000)

    @unittest.skipUnless(sys.platform == 'linux', 'POSIX endpoint')
    def test_exact_endpoint_wire_bound_and_http_refusal(self):
        import endpoint
        reply = dict(stdout='é"\\\n'*80, stderr='', returncode=0)
        size = len((json.dumps(reply, ensure_ascii=False)+'\n').encode())
        with patch.object(endpoint, 'WEB_HISTORY_BYTES', size):
            self.assertIs(endpoint._bounded_web_history(reply), reply)
        with patch.object(endpoint, 'WEB_HISTORY_BYTES', size-1):
            answer = endpoint._bounded_web_history(reply)
        self.assertLess(len((json.dumps(answer, ensure_ascii=False)+'\n').encode()), size-1)
        with patch.object(self.backend, '_endpoint', return_value=answer) as call, \
                self.assertRaises(web.HttpError) as error:
            self.read()
        self.assertEqual(error.exception.status, 413)
        call.assert_called_once()


if __name__ == '__main__':
    unittest.main()
