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
import test_coordinator_rules_endpoint as helpers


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
            cases = [(True, 'win32')]
            if sys.platform == 'linux':
                # Another system lacks the signals that the read asks for after the platform.
                cases += [(False, 'linux'), ('yes', 'linux')]
            for enabled, platform in cases:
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
        # The only pointer of the only checkpoint is written with an escape, so no plain token is there to find.
        for plain, spelled, found in (('task:trial-linked', r't\u0061sk:trial-linked', ({'trial-linked'}, set())),
                                      ('decision:trial-linked', r'decision\u003atrial-linked', ({'trial-linked'}, set())),
                                      ('comment:linked', r'c\u006fmment:linked', (set(), {'linked'}))):
            with self.subTest(spelled=spelled):
                data = rows()
                save_cp(data, 'point', open_items=[dict(blocker(), source=plain)])
                self.assertEqual(task_direct._pointers(data[0], PROJECT), found)
                escaped = dict(data[0], comments=[dict(c, text=c['text'].replace(plain, spelled))
                                                  for c in data[0]['comments']])
                [body] = [c['text'] for c in escaped['comments'] if c['text'].startswith(b.PREFIX)]
                self.assertIn(spelled, body)
                for token in ('task:', 'decision:', 'comment:'):
                    self.assertNotIn(token, body)
                self.assertEqual(task_direct._pointers(escaped, PROJECT), found)
        simple = rows()
        save_cp(simple, 'point', open_items=[dict(blocker(), source='plain text')])
        with patch.object(b, 'checkpoint_state', side_effect=AssertionError('chain parsed twice')):
            self.assertEqual(task_direct._pointers(simple[0], PROJECT), (set(), set()))

    def test_only_pointer_and_label_characters_enter_the_query(self):
        """Every value that is put between quotes in a query passes _quoted (M-P1)."""
        import task_direct
        self.assertEqual(task_direct._quoted({'pp-b', 'a.b_c/d#e:f'}), "'a.b_c/d#e:f','pp-b'")
        for bad in ("pp-a'", "x' OR '1", "'", 'a"b', 'a`b', 'a\\', 'a b', 'a;b', 'a\n', 'a,b', 'a(b', '紙', '', 'x' * 201):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                task_direct._quoted({'pp-b', bad})
        with self.assertRaises(ValueError):
            task_direct._quoted(set())

    def test_a_pointer_asks_for_every_kind_of_record_anchor(self):
        """A pointer may name any record anchor; without its records it would read as an ordinary task (M-P3)."""
        import task_direct
        from reserved_comments import RECORD_ANCHOR_LABELS
        data = rows()
        plain = task_direct._related_sql('pp', data, PROJECT, TASK)
        self.assertNotIn("'open-item'", plain)               # no pointer: only the catalogs of the page
        save_cp(data, 'point', open_items=[dict(blocker(), source='task:trial-anchor')])
        asked = task_direct._related_sql('pp', data, PROJECT, TASK)
        self.assertIn('open-item', RECORD_ANCHOR_LABELS)
        for label in RECORD_ANCHOR_LABELS:
            self.assertIn("'%s'" % label, asked)

    def client(self, owners, environment):
        """One task read against a client that answers at once; the rows and the call that started the client."""
        import agent_page_direct as direct
        import task_direct
        from test_history_direct import answer
        empty = b'related\ncomment_id,issue_id,author,created_at,size,text\n'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / 'deployment.private.json').write_text(json.dumps(dict(port='9876', password='synthetic')))
            proc = Mock()
            proc.communicate.return_value = (b'finished\ncomplete\n', b'')
            proc.returncode = 0
            with patch.object(direct, 'project_database', return_value='pp'), \
                    patch.object(direct, 'database_owners', return_value=owners), \
                    patch('admin.environment', return_value=environment), \
                    patch.object(task_direct, '_read_until', side_effect=[answer(), empty, b'correction\nflag\n']), \
                    patch('subprocess.Popen') as popen:
                popen.return_value.__enter__.return_value = proc
                return b._direct_task_rows(path, 'pp', 'pp-a'), popen

    @unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
    def test_a_database_that_is_not_this_project_s_alone_is_not_read(self):
        """A database that two projects name, or another one's, is left to the export (M-P5)."""
        environment = dict(DOLT_CLI_PASSWORD='synthetic')
        self.assertEqual(self.client({'pp': ['pp']}, environment)[0][0]['id'], 'pp-a')
        for owners in ({'pp': ['pp', 'pq']}, {'pp': ['pq']}, {'pq': ['pp']}, {}):
            with self.subTest(owners=owners):
                result, popen = self.client(owners, environment)
                self.assertIsNone(result)
                popen.assert_not_called()

    @unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
    def test_the_client_gets_the_password_under_one_name_only(self):
        """No second variable, and no argument, carries the password to the client (M-P6)."""
        result, popen = self.client({'pp': ['pp']}, dict(DOLT_CLI_PASSWORD='synthetic-word', COPY='synthetic-word',
                                                         OTHER='keep'))
        self.assertIsNotNone(result)
        self.assertEqual(popen.call_args.kwargs['env'], dict(DOLT_CLI_PASSWORD='synthetic-word', OTHER='keep'))
        self.assertNotIn('synthetic-word', ' '.join(popen.call_args.args[0]))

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


@unittest.skipUnless(sys.platform == 'linux' and helpers.fixture.BD, 'Linux with real bd and dolt')
class RealBrief(helpers.RulesHelpers, unittest.TestCase):
    """task_direct.read against the real bd and dolt: what `brief` says is what it says from the export."""

    def ok(self, *args):
        done = self.r.bd(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_the_direct_answer_is_the_export_s_byte_for_byte(self):
        import task_direct
        from reserved_comments import OPEN_ITEM_PREFIX, is_record_anchor
        task = self.task('Direct "task", 紙')
        targets = [self.task('Target %d' % n) for n in range(10)]
        for n, target in enumerate(reversed(targets)):
            self.ok('dep', 'add', task, target, '--type', 'related' if n % 3 == 0 else 'blocks')
        # An anchor of the one family that is no catalog of the page: only the pointer brings its records.
        anchor = self.task('Anchor')
        self.ok('label', 'add', anchor, 'open-item')
        self.ok('comments', 'add', anchor, OPEN_ITEM_PREFIX + '{}')
        linked = self.task('Linked')
        self.ok('comments', 'add', linked, 'Evidence, "quoted"\nsecond line')
        self.ok('comments', 'add', task, 'First, "second", third\n\nrelated\nend, 紙\r\nboundary\n, last,')
        rows = {r['id']: r for r in self.rows()}
        self.assertTrue(is_record_anchor(rows[anchor]))
        self.assertGreater(len(rows[task]['dependencies']), 8)
        [evidence] = rows[linked]['comments']
        source = 'task:%s task:%s comment:%s task:pp-absent' % (anchor, linked, evidence['id'])
        point = dict(schema_version=1, task=task, previous=None,
                     activity_cursor=b.activity_cursor(b.snapshot(self.rows(), 'pp', task)),
                     source_commit='abc123', branch='work/sample', intent='Sample', acceptance='Sample',
                     summary='Sample', next_action='Sample', open_items=[dict(blocker(), source=source)], resolved=[])
        b.save_checkpoint(self.rows(), 'pp', task, point, 'op', lambda args: self.ok(*args), provenance_writes=True)

        def answer(options, direct):
            exports, given = [], []

            def run(argv):
                exports.append(argv)
                return self.ok(*argv)
            run.lifecycle_project = self.project
            real = task_direct.read

            def read(*args, **kwargs):
                given.append(real(*args, **kwargs) if direct else None)
                return given[-1]
            with patch.object(task_direct, 'read', side_effect=read):
                text = b.execute(self.root, self.project, 'pp', 'op', 'brief', [task, *options], {}, run)
            self.assertEqual(len(given), 1)
            if direct:
                self.assertIsNotNone(given[0], 'the direct read was not used')
                self.assertEqual(exports, [])
            else:
                self.assertEqual(exports, [['export', '--all']])
            return text

        for options in ([], ['--json'], ['--full'], ['--full', '--json']):
            with self.subTest(options=options):
                old, new = answer(options, False), answer(options, True)
                self.assertEqual(new.encode('utf-8'), old.encode('utf-8'))
        result = json.loads(answer(['--json'], True))
        self.assertEqual((10, 2), (result['dependencies']['total'], result['dependencies']['omitted']))
        [pointers] = [v['pointers'] for v in result['unresolved']['pointer_items'].values()]
        self.assertEqual([p['state'] for p in pointers], ['unavailable', 'live', 'live', 'unavailable'])


if __name__ == '__main__':
    unittest.main()
