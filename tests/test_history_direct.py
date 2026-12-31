"""Compare direct history against the existing canonical export and cursor paths."""
import csv
import io
import json
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import briefing
import agent_page_direct as direct
import test_coordinator_rules_endpoint as helpers


RUN = subprocess.run


def encode(item):
    return json.dumps(item, ensure_ascii=False).encode().hex().encode()


def answer(text='text, "quotes", \r\n零'):
    d = direct
    row = dict.fromkeys(d.ISSUE_COLUMNS)
    row.update(id='pp-a', title='Example', issue_type='task', status='open', priority=2,
               created_at='2026-10-01 00:00:00', updated_at='2026-10-01 00:00:00', compaction_level=0,
               _labels=['blue'], _deps=[], _blocking_dependents=0, _count=1)
    comment = dict(id='one', issue_id='pp-a', author='author', created_at=row['created_at'])
    comment['_bytes'] = len(text.encode())
    records = io.StringIO(newline='')
    # Python 3.10 treats NUL as the unset escape character when writing.
    writer = csv.writer(records, lineterminator='\n', escapechar='^')
    for payload in ['record_data', 'i:'+encode(row).decode(), 'record_data',
                    'c:'+encode(comment).decode()+':'+text, 'record_data', 'end']:
        writer.writerow([payload])
    return records.getvalue().encode()


class ReaderTests(unittest.TestCase):
    def test_matching_cache_is_used_only_for_known_data(self):
        from coordination import atomic
        data = {'entries': [{'body': 'x'*17000}]}
        path = self.root/'saved.json'
        record = dict(data=data, rules_version=briefing.HISTORY_SNAPSHOT_RULES_VERSION,
                      captured_at='2026-12-29T00:00:00+00:00')
        atomic(path, record)
        with patch.object(briefing.record_json, 'loads', wraps=briefing.record_json.loads) as parser:
            self.assertEqual(briefing._read_history_snapshot(path, data), record)
            parser.assert_not_called()
            self.assertEqual(briefing._read_history_snapshot(path), record)
            parser.assert_called_once()
        path.write_text('{"captured_at":"first","captured_at":"second"}')
        with self.assertRaises(ValueError):
            briefing._read_history_snapshot(path, data)

    def test_large_continuation_keeps_exact_bytes_and_verifies_integrity(self):
        from coordination import atomic
        body = 'x'*1100000
        data = {'entries': [{'body': body}, {'body': 'text, "quotes", \r\n零'}]}
        path = self.root/'saved.json'
        record = dict(data=data, rules_version=briefing.HISTORY_SNAPSHOT_RULES_VERSION,
                      captured_at='2026-12-29T00:00:00+00:00')
        atomic(path, record)
        with patch.object(briefing.record_json, 'loads', wraps=briefing.record_json.loads) as parser:
            saved = briefing._read_history_snapshot(path, skip_bodies=True)
            self.assertEqual(saved, record)
            self.assertEqual(parser.call_count, 1)
            self.assertLess(len(parser.call_args.args[0]), 512)
        # A marker in an unrelated field must not become part of an entry.
        ambiguous = dict(record, body=body)
        self.assertIsNone(briefing._large_history_snapshot(json.dumps(ambiguous, sort_keys=True)))
        digest = briefing.content_hash(data)
        cache = self.root/'.history-snapshots'
        cache.mkdir()
        record['data']['entries'][0]['body'] += '!'
        atomic(cache/(digest+'.json'), record)
        cursor = briefing.token({'snapshot': digest, 'v': briefing.HISTORY_SNAPSHOT_RULES_VERSION})
        with self.assertRaisesRegex(ValueError, 'integrity mismatch'):
            briefing.execute(self.root, self.root, 'pp', 'reader', 'history',
                             ['pp-a', '--cursor', cursor, '--json'], {}, Mock())
        self.run_sql.assert_not_called()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = dict(port='9876', password='synthetic-password')
        self.write_config()
        for method, value in [('project_database', 'pp'), ('database_owners', {'pp': ['pp']})]:
            mock = patch.object(direct, method, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        proc = patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, answer(), b''))
        self.run_sql = proc.start()
        self.addCleanup(proc.stop)

    def write_config(self):
        (self.root/'deployment.private.json').write_text(json.dumps(self.cfg))

    def test_live_gate_precedes_data_even_for_a_continuation_or_one_entry(self):
        from http_service import ApiHandler, CAP_READ, HttpError, forbidden, not_found
        handler = object.__new__(ApiHandler)
        ctx = SimpleNamespace(params={'pid': 'pp', 'tid': 'pp-a'}, query={'cursor': 'invalid'})
        handler._project = Mock(side_effect=forbidden('Revoked'))
        handler.backend = Mock()
        for route in (handler.tasks_history, handler.tasks_history_entry):
            with self.assertRaises(HttpError) as caught:
                route(ctx)
            self.assertEqual(caught.exception.status, 403)
            handler._project.assert_called_with(ctx, CAP_READ)
            handler.backend.get_task.assert_not_called()
        handler._project.side_effect = None
        handler.backend.get_task.side_effect = not_found('Task gone')
        for route in (handler.tasks_history, handler.tasks_history_entry):
            with self.assertRaises(HttpError) as caught:
                route(ctx)
            self.assertEqual(caught.exception.status, 404)
        self.assertEqual(handler.backend.get_task.call_count, 2)
        handler.backend.task_history.assert_not_called()
        handler.backend.task_history_entry.assert_not_called()
        self.run_sql.assert_not_called()

    @unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
    def test_one_read_only_process_for_one_task_and_its_events(self):
        rows = briefing._direct_history_rows(self.root, 'pp', 'pp-a')
        self.assertEqual(rows[0]['comments'][0]['text'], 'text, "quotes", \r\n零')
        self.run_sql.assert_called_once()
        args, kwargs = self.run_sql.call_args
        sql = kwargs['input'].decode()
        self.assertTrue(sql.startswith('START TRANSACTION READ ONLY;'))
        self.assertTrue(sql.endswith('COMMIT;\n'))
        self.assertIn("depends_on_issue_id='pp-a'", sql)
        self.assertIn("issue_type='event'", sql)
        self.assertNotIn('depends_on_status', sql)
        self.assertNotIn(self.cfg['password'], repr(args)+sql)
        self.assertLessEqual(kwargs['timeout'], briefing._HISTORY_CLIENT_SECONDS)
        self.assertGreater(kwargs['timeout'], briefing._HISTORY_CLIENT_SECONDS - 1)

    def test_deployment_switch_and_platform(self):
        self.cfg['history_direct_read'] = False
        self.write_config()
        self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
        self.cfg.pop('history_direct_read')
        self.write_config()
        with patch.object(sys, 'platform', 'darwin'):
            self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
        self.run_sql.assert_not_called()

    def test_missing_or_ambiguous_server_and_invalid_id(self):
        with patch.object(direct, 'project_database', side_effect=ValueError):
            self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
        with patch.object(direct, 'database_owners', return_value={'pp': ['pp', 'qq']}):
            self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
        self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-invalid!'))
        self.run_sql.assert_not_called()

    def test_unavailable_bad_or_timed_out_client_uses_export(self):
        for failure in [FileNotFoundError(), subprocess.TimeoutExpired('dolt', 1),
                        subprocess.CompletedProcess([], 1, b'', b'failure'),
                        subprocess.CompletedProcess([], 0, b'garbage', b''),
                        subprocess.CompletedProcess([], 0, answer().split(b'c:')[0]+b'end\n', b'')]:
            with self.subTest(failure=type(failure).__name__):
                self.run_sql.side_effect = [failure]
                run = Mock(spec=[], return_value='{"id":"pp-a","title":"exported"}\n')
                result = briefing.execute(self.root, self.root, 'pp', 'reader', 'history',
                                          ['pp-a', '--json'], {}, run)
                self.assertEqual(json.loads(result)['total_entries'], 0)
                run.assert_called_once_with(['export', '--all'])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
    def test_slow_client_is_reaped_at_the_limit(self):
        argv = [sys.executable, '-c', 'import time; time.sleep(20)', '--result-format', 'json']
        self.run_sql.side_effect = RUN
        with patch.object(direct, 'dolt_argv', return_value=argv):
            start = time.monotonic()
            self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
            self.assertLess(time.monotonic()-start, briefing.DIRECT_TASK_READ_SECONDS + 1.0)
        self.run_sql.assert_called_once()

    def test_framing_cannot_add_comments_or_hide_bad_records(self):
        for body in ['end', 'record_data', 'a,b', 'a""b', '\r\nend\nc:foo:bar', 'c:00:', 'a\x00b', '紙']:
            with self.subTest(body=body):
                rows = briefing._decode_history(answer(body), 'pp', 'pp-a', float('inf'))
                self.assertEqual(rows[0]['comments'][0]['text'], body)
        for raw in [answer()+b'junk', answer('abc').replace(b':abc', b':ab'), answer().split(b'end\n')[0]]:
            with self.assertRaises(ValueError):
                briefing._decode_history(raw, 'pp', 'pp-a', float('inf'))

    def test_decoder_never_json_parses_body(self):
        text = b'x' * 17000
        raw = answer(text.decode())
        with patch.object(json, 'loads', wraps=json.loads) as loads:
            rows = briefing._decode_history(raw, 'pp', 'pp-a', float('inf'))
        self.assertEqual(rows[0]['comments'][0]['text'], text.decode())
        self.assertTrue(all(len(call.args[0]) < len(text) for call in loads.call_args_list))


@unittest.skipUnless(sys.platform == 'linux' and helpers.fixture.BD, 'requires Linux and real bd plus dolt')
class CanonicalComparison(helpers.RulesHelpers, unittest.TestCase):
    def history(self, tid, args=()):
        return self.endpoint('history', 'reader', [tid, *args, '--json'])

    def compare(self, tid, args=()):
        with patch.object(briefing, '_direct_history_rows', return_value=None):
            old = self.history(tid, args)
        # A silent fallback must fail this test. The prior read also fixes captured_at.
        with patch.object(briefing, 'exported_rows', side_effect=AssertionError('unexpected full export')):
            new = self.history(tid, args)
        self.assertEqual(old, new)
        self.assertEqual(new['returncode'], 0)
        return json.loads(new['stdout'])

    def bd(self, *args):
        proc = self.r.bd(*args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_selectors_and_exact_continuation_in_both_directions(self):
        from tools.slow_pages.make_installation import checkpoint
        rng = random.Random(31209)
        tid = self.task('History sample', assignee='worker')
        parent = self.task('Parent')
        self.bd('dep', 'add', tid, parent)
        self.bd('label', 'add', tid, 'sample')
        contribution = self.contribute(tid, 'worker')
        key = json.loads(contribution['stdout'])['comment_id']
        self.assertEqual(self.approve(tid, 'ops', key)['returncode'], 0)
        for _ in range(7):
            self.bd('comments', 'add', tid, rng.choice(['First', 'Café', '紙', 'a\r\nb']))
        self.bd('comments', 'add', tid, 'x'*6000)
        self.bd('comments', 'add', tid, checkpoint('pp', tid, None, 1))
        self.bd('comments', 'add', tid, 'After checkpoint')
        self.bd('comments', 'add', tid, 'Kind: reference-entry-v1\n{}')
        event = json.loads(self.bd('create', 'Event', '--type', 'event', '--parent', tid,
                                   '--description', 'Recorded change', '--json'))['id']
        self.bd('comments', 'add', event, 'Event annotation')
        self.bd('comments', 'add', event, 'Kind: reference-entry-v1\n{}')
        first = self.compare(tid, ['--limit', '2'])
        for opts in (['--recent', '3'], ['--order', 'oldest'], ['--order', 'newest', '--whole'],
                     ['--kind', 'event'], ['--kind', 'comment'], ['--since-checkpoint'],
                     ['--since-my-checkpoint'], ['--since', first['entries'][0]['timestamp']],
                     ['--body-budget', '256'], ['--entry-id', first['entries'][0]['entry_id']],
                     ['--entry-id', 'missing']):
            with self.subTest(options=opts):
                self.compare(tid, opts)
        later = ['--cursor', first['next_cursor']]
        before = self.history(tid, later)
        self.bd('comments', 'add', tid, 'Later change')
        with patch.object(briefing, '_direct_history_rows', side_effect=AssertionError('cursor queried live data')):
            self.assertEqual(self.history(tid, later), before)
        self.assertNotEqual(first['snapshot'], self.compare(tid)['snapshot'])

    def test_refused_dependency_uses_export_for_history_and_cursors(self):
        tid = self.task('History with numeric dependency metadata')
        self.bd('dep', 'add', tid, self.task('Target'))
        for text in ('First', 'Second', 'Third'):
            self.bd('comments', 'add', tid, text)
        self.bd('sql', """UPDATE dependencies SET metadata='{"a":-0}' WHERE issue_id='%s'""" % tid)

        def pages():
            first = self.history(tid, ['--limit', '2'])
            self.assertEqual(first['returncode'], 0)
            page = json.loads(first['stdout'])
            for field in ('snapshot', 'activity_cursor', 'next_cursor'):
                self.assertTrue(page[field])
            second = self.history(tid, ['--cursor', page['next_cursor']])
            self.assertEqual(second['returncode'], 0)
            return first, second

        with patch.object(briefing, '_history_direct_enabled', return_value=False):
            expected = pages()
        with patch.object(direct, 'export_rows', wraps=direct.export_rows) as decode, \
                patch.object(briefing, 'exported_rows', wraps=briefing.exported_rows) as export:
            self.assertEqual(pages(), expected)
            decode.assert_called_once()
            export.assert_called_once()

    def test_working_set_and_malformed_structured_record(self):
        tid = self.task('Changed before commit')
        self.bd('comments', 'add', tid, 'Kind: task-checkpoint-v1\n{bad record')
        old = self.compare(tid)
        self.bd('sql', "UPDATE issues SET title='Changed title' WHERE id='%s'" % tid)
        try:
            self.assertNotEqual(self.compare(tid)['snapshot'], old['snapshot'])
            self.compare(tid, ['--since-checkpoint'])
        finally:
            self.bd('sql', "CALL DOLT_COMMIT('-Am', 'Save changed sample')")
        self.compare(tid)

    def test_unknown_task_takes_original_error_path(self):
        for tid in ('pp-missing', 'qq-other'):
            with self.subTest(tid=tid):
                self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', tid))

                def outcome():
                    try:
                        return self.history(tid)
                    except ValueError as exc:
                        return type(exc), str(exc)

                with patch.object(briefing, '_direct_history_rows', return_value=None):
                    expected = outcome()
                self.assertEqual(outcome(), expected)
