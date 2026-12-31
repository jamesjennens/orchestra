"""Compare complete exports to deliberately reduced, invented task-page inputs."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing as b
import lifecycle
import web_lifecycle
import review_workflow
from test_briefing import PROJECT, TASK, rows, comment, blocker, save_cp
from test_lifecycle import NativeStore
import test_reference_records as refs
import test_capability_records as caps
import test_proposal_records as proposals


def fixture():
    data = rows()
    store = NativeStore().seed()
    data[0].update(labels=store.rows[0]['labels'] + ['calendar', 'review'], issue_type='epic',
                   dependencies=[dict(type='blocks', depends_on_id='other-blocker')])
    data.extend(store.rows[1:])
    data.extend(dict(id='trial-child%d' % i, status='open', issue_type='task', title='Child',
                     dependencies=[dict(type='parent-child', depends_on_id=TASK)],
                     comments=[comment('noise%d' % i, 'unrelated')]) for i in range(300))
    data.append(dict(id='trial-linked', title='Linked', issue_type='decision', status='closed',
                     close_reason='superseded', comments=[comment('linked', 'pointer evidence')]))
    save_cp(data, 'point', open_items=[dict(blocker(), id='i%d' % i, source=(
        'task:trial-linked comment:linked decision:trial-linked task:trial-absent ref:calendar.trading'
        if i == 0 else 'task:trial-absent')) for i in range(12)])
    return data


def outcome(call):
    try:
        return json.dumps(call(), ensure_ascii=False)
    except (ValueError, web_lifecycle.LifecycleError) as exc:
        return type(exc).__name__, getattr(exc, 'status', None), str(exc)


class Projection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    def compare(self, full, reduced):
        def brief(data):
            return b.brief(data, PROJECT, TASK, operators=proposals.OPS, actor=proposals.COORD,
                           journal=self.path)
        self.assertEqual(outcome(lambda: brief(full)), outcome(lambda: brief(reduced)))
        return brief(reduced)

    def test_task_page_dependencies(self):
        data = fixture()
        chosen = data[:3] + [data[-1]]
        narrow = chosen[:3] + [{k: v for k, v in chosen[-1].items()
                                if k in ('id', 'issue_type', 'title', 'status', 'close_reason', 'comments')}]
        result = self.compare(data, narrow)
        self.assertEqual(result['dependencies']['items'][0]['depends_on_id']['text'], 'other-blocker')
        states = result['unresolved']['pointer_items']['i0']['pointers']
        self.assertEqual([v['state'] for v in states[:4]], ['superseded', 'live', 'live', 'unavailable'])
        self.assertNotEqual(b.brief(data[:3], PROJECT, TASK)['unresolved'], result['unresolved'])
        self.assertEqual(result['lifecycle']['implemented']['value'], 'passed')
        self.assertEqual(b.snapshot(data, PROJECT, TASK), b.snapshot(chosen[:3], PROJECT, TASK))
        self.assertEqual(review_workflow.project(b.task_row(data, TASK)),
                         review_workflow.project(b.task_row(data[:1], TASK)))
        for coordinate in (False, True):
            def read(source):
                run = Mock(spec=[], return_value=''.join(json.dumps(r)+'\n' for r in source))
                run.lifecycle_project = self.path
                return web_lifecycle.read(TASK, 'reader', run, self.path, coordinate=coordinate)
            self.assertEqual(read(data), read(data[:3]))

    def test_catalogs_need_comments(self):
        for case, kind in ((refs.ReferenceCase, 'reference-review'), (caps.CapabilityCase, 'capability'),
                           (proposals.ProposalCase, 'proposal-review')):
            with self.subTest(kind=kind):
                f = case()
                f.setUp()
                try:
                    if case is refs.ReferenceCase:
                        f.propose()
                        f.accept(1, f.sha(1))
                    elif case is caps.CapabilityCase:
                        f.propose()
                        f.batch([f.item()])
                    else:
                        f.submit()
                    data = fixture()
                    anchors = [{k: v for k, v in r.items() if k in
                                ('id', 'labels', 'comments', 'issue_type', 'title', 'status', 'description')}
                               for r in f.native.rows if r.get('labels')]
                    result = self.compare(data + f.native.rows, data[:3] + [data[-1]] + anchors)
                    self.assertIn(kind, [item['kind'] for item in result['attention']])
                    self.assertNotIn(kind, [item['kind'] for item in b.brief(
                        data + [dict(a, comments=[]) for a in anchors], PROJECT, TASK)['attention']])
                finally:
                    f.doCleanups()

    def test_one_task_alone_does_not_export(self):
        data = fixture()
        reduced = data[:3] + [data[-1]]
        for options in ([], ['--full'], ['--items-offset', '2', '--items-limit', '7'],
                        ['--no-standards'], ['--no-scores'], ['--full', '--no-scores', '--no-standards']):
            for mode in ([], ['--json']):
                def execute(run):
                    return b.execute(self.path, self.path, PROJECT, 'reader', 'brief',
                                     [TASK, *mode, *options], {}, run)
                with patch.object(b, '_direct_task_rows', return_value=None, create=True):
                    expected = execute(lambda argv: ''.join(json.dumps(r)+'\n' for r in data))
                calls = []
                with patch.object(b, '_direct_task_rows', return_value=reduced, create=True):
                    answer = execute(lambda argv: calls.append(argv) or ''.join(json.dumps(r)+'\n' for r in data))
                self.assertEqual(calls, [])
                self.assertEqual(answer, expected)


class Limits(unittest.TestCase):
    def test_independent_switch_unsupported_platform_and_bad_data(self):
        self.assertTrue(hasattr(b, '_direct_task_rows'))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            for enabled, platform in ((False, 'linux'), (True, 'win32'), ('yes', 'linux')):
                (path / 'deployment.private.json').write_text(json.dumps(
                    dict(brief_direct_read=enabled, history_direct_read=True)))
                with patch.object(sys, 'platform', platform), patch('subprocess.Popen') as client:
                    self.assertIsNone(b._direct_task_rows(path, PROJECT, TASK))
                    client.assert_not_called()

    def test_doubt_and_deadline_use_existing_export(self):
        self.assertTrue(hasattr(b, '_direct_task_rows'))
        import time
        import agent_page_direct
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / 'deployment.private.json').write_text(json.dumps(
                dict(port='9876', password='synthetic', history_direct_read=False)))
            with patch.object(agent_page_direct, 'project_database', return_value=PROJECT), \
                    patch.object(agent_page_direct, 'database_owners', return_value={PROJECT: [PROJECT]}):
                for program in ("print('record_data\\nend')", "import time; time.sleep(20)"):
                    with patch.object(agent_page_direct, 'dolt_argv', return_value=[
                            sys.executable, '-c', program, '--result-format', 'json']):
                        run = Mock(spec=[], return_value=json.dumps(rows()[0])+'\n')
                        start = time.monotonic()
                        result = b.execute(path, path, PROJECT, 'reader', 'brief', [TASK, '--json'], {}, run)
                        self.assertLess(time.monotonic()-start, b.DIRECT_TASK_READ_SECONDS + 1.5)
                        self.assertEqual(json.loads(result)['task'], TASK)
                        run.assert_called_once_with(['export', '--all'])


class CornerCases(unittest.TestCase):
    def test_export_and_reduced_bytes_or_exact_error(self):
        from reserved_comments import REFERENCE_ENTRY_PREFIX
        cases = []
        for changes in (dict(status='closed'), dict(issue_type='merge-slot'),
                        dict(labels=['reference'], comments=[comment('rec', REFERENCE_ENTRY_PREFIX+'{}')]),
                        dict(comments=[comment('bad', b.PREFIX+'{')])):
            row = dict(rows()[0], **changes)
            cases.append([row])
        cases.append(rows() + rows())
        cases.append([])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            for focused in cases:
                full = focused + [dict(id='trial-extra', issue_type='task', title='Unrelated')]
                for opts in ([], ['--full'], ['--json', '--no-standards', '--no-scores']):
                    def execute(direct):
                        with patch.object(b, '_direct_task_rows', return_value=direct):
                            return b.execute(path, path, PROJECT, 'reader', 'brief', [TASK, *opts], {},
                                             lambda args: ''.join(json.dumps(r)+'\n' for r in full))
                    self.assertEqual(outcome(lambda: execute(None)), outcome(lambda: execute(focused)))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
    def test_one_read_only_client_and_exact_pointer_lookup(self):
        import agent_page_direct as direct
        import task_direct
        from test_history_direct import answer
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path/'deployment.private.json').write_text(json.dumps(dict(port='9876', password='test')))
            proc = Mock()
            proc.communicate.return_value = (b'finished\ncomplete\n', b'')
            proc.returncode = 0
            with patch.object(direct, 'project_database', return_value='pp'), \
                    patch.object(direct, 'database_owners', return_value={'pp':['pp']}), \
                    patch.object(task_direct, '_read_until', side_effect=[answer(), b'related\ncomment_id,issue_id,author,created_at,size,text\n', b'correction\nflag\n']) as first, \
                    patch('subprocess.Popen') as popen:
                popen.return_value.__enter__.return_value = proc
                result = b._direct_task_rows(path, 'pp', 'pp-a')
                self.assertEqual(result[0]['id'], 'pp-a')
                popen.assert_called_once()
                self.assertIn('START TRANSACTION READ ONLY', first.call_args_list[0].args[1])
                self.assertNotIn('COMMIT;', first.call_args_list[0].args[1])
                self.assertIn(b'COMMIT;', proc.communicate.call_args.args[0])
            self.assertEqual(task_direct._pointers(fixture()[0], PROJECT),
                             ({'trial-linked', 'trial-absent'}, {'linked'}))

    def test_pointer_discovery_skips_non_pointer_chains_and_handles_escapes(self):
        import task_direct
        task = fixture()[0]
        escaped = dict(task, comments=[dict(c, text=c['text'].replace('task:', r't\u0061sk:'))
                                       for c in task['comments']])
        self.assertEqual(task_direct._pointers(escaped, PROJECT), ({'trial-linked', 'trial-absent'}, {'linked'}))
        simple = rows()
        save_cp(simple, 'point', open_items=[dict(blocker(), source='plain text')])
        with patch.object(b, 'checkpoint_state', side_effect=AssertionError('chain parsed twice')):
            self.assertEqual(task_direct._pointers(simple[0], PROJECT), (set(), set()))

    def test_bad_catalog_or_duplicate_comment_cannot_change_pointer_visibility(self):
        import task_direct
        import time
        row = dict(id='trial-other', labels=['reference'], title='Sample', issue_type='task',
                   status='open', description='', assignee=None, close_reason=None)
        c = dict(id='duplicate', text='sample', author='reader', issue_id=row['id'],
                 created_at='2026-01-01 00:00:00')
        for comments in ([c, c], [dict(c, created_at='')], [dict(c, id=None)]):
            from test_task_candidates import Candidates
            raw = Candidates.response(dict(row, comments=comments))
            with self.assertRaises(ValueError):
                task_direct._related(raw, [], time.monotonic() + 1)

    def test_native_body_column_keeps_legacy_fragments_and_multiline_text(self):
        import csv
        import io
        from test_history_direct import answer
        self.assertIn('c.text AS body', b._history_query('pp', 'pp-a'))
        for text in ('', '汉字', 'a,b', 'x' * 17000, 'a\nend\n"c:00:"\r\n', 'record_data,body'):
            raw = answer(text)
            prev = b._decode_history(raw, 'pp', 'pp-a', float('inf'))
            stream = io.StringIO(newline='')
            writer = csv.writer(stream, lineterminator='\n')
            for fields in csv.reader(io.StringIO(raw.decode(), newline='')):
                if fields[0].startswith('c:'):
                    tag, metadata, body = fields[0].split(':', 2)
                    writer.writerow(['record_data', 'body'])
                    writer.writerow(['c:' + metadata, body])
                else:
                    writer.writerow(fields)
            current = b._decode_history(stream.getvalue().encode(), 'pp', 'pp-a', float('inf'))
            self.assertEqual(prev, current)
