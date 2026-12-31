"""Whole-row parity on the pinned native schema, including sparse and unusual values."""
import csv
import io
import json
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).parent)]
import agent_page_direct as direct
import briefing
import test_coordinator_rules_endpoint as helpers
import test_history_direct as history

COLUMNS = dict(issues=direct.ISSUE_COLUMNS, dependencies=direct.DEPENDENCY_COLUMNS,
               comments=direct.COMMENT_COLUMNS, labels=direct.LABEL_COLUMNS)
STAMP = '2026-01-02 03:04:05'
BASE = dict(issues=dict(title='Item', description='', design='', notes='', acceptance_criteria='',
                        created_at=STAMP, updated_at=STAMP),
            dependencies=dict(type='blocks', created_by='worker', created_at=STAMP, depends_on_issue_id='pp-end'),
            comments=dict(author='reader', text='Note', created_at=STAMP), labels=dict(label='flag'))

# Keep these as JSON text through the insert, in particular the sign of zero.
LARGE_INTEGERS = (str(2**55), str(-2**63), str(10**17 + 16))
UNSAFE_DEPENDENCIES = (
    '{"s":"a\u2028b"}', '{"s":"a\u2029b"}', '{"k\u2028x":true}', '{"k\u2029x":true}',
    *LARGE_INTEGERS, '-0', '-0.0', '{"a":-0}', '1.25', '[{"a":[[1]]}]',
    '"é"', json.dumps('a\x1fb'), '"\x7f"',
)
SAFE_DEPENDENCY = '{"z":[" ~",true,false,null],"a":{"x":"<&>"}}'
EXPONENTS = '[1e22,1e-9,1e-6,1e-5,-1.2,1.0]'


def comparable(row):
    """Only dependency order is unspecified. Keep duplicates and JSON types."""
    if 'dependencies' in row:
        row = dict(row, dependencies=sorted(row['dependencies'], key=lambda d: json.dumps(d, sort_keys=True)))
    return json.dumps(row, sort_keys=True, ensure_ascii=False)


def literal(value):
    if value is None:
        return 'NULL'
    return "'" + str(value).replace('\\', '\\\\').replace("'", "''") + "'"


def insert(table, data):
    return 'INSERT INTO %s (%s) VALUES (%s);' % (table, ','.join('`%s`' % k for k in data),
                                               ','.join(map(literal, data.values())))


def values(kind):
    if kind == 'json':
        return [None, '', 'null', '{}', '[]', 'false', '0', '""', '"紙"', '{"clé":"紙"}', '{"z":1,"a":"<&>"}']
    if kind == 'datetime':
        return [None, '', '0', '紙', STAMP]
    if kind.startswith(('int', 'bigint', 'tinyint')):
        return [None, '', '0', '1', '紙']
    return [None, '', '0', '紙']


@unittest.skipUnless(sys.platform == 'linux' and helpers.fixture.BD, 'Linux with real bd and dolt')
class ClosedSources(helpers.RulesHelpers, unittest.TestCase):
    def check_closed_sources(self, issue_type, links, expected_count):
        import admin
        created = self.r.bd('create', 'Open target', '--type', issue_type, '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        target = json.loads(created.stdout)['id']
        sources = []
        for link in links:
            source = self.task('Closed source for ' + link)
            sources.append(source)
            added = self.r.bd('dep', 'add', source, target, '--type', link)
            self.assertEqual(added.returncode, 0, added.stderr)
            closed = self.r.bd('close', source, '--force')
            self.assertEqual(closed.returncode, 0, closed.stderr)

        # Wait for the ordinary index cut to pass the stored (rounded) times.
        exported = {row['id']: row for row in self.rows() if row.get('_type') == 'issue'}
        latest = max(exported[key]['updated_at'] for key in sources).replace('T', ' ').rstrip('Z')
        db = admin.project_metadata_document(self.root, 'pp')['dolt_database']
        projects = [('pp', db)]
        stop = time.monotonic() + 15
        while True:
            clock = direct.batch_clock(direct.run_batch(self.root, direct.build_guard_batch(projects)))
            cut = direct.index_time(clock)
            if cut > latest:
                break
            self.assertLess(time.monotonic(), stop)
            time.sleep(0.25)
        batch = direct.build_batch(projects, {'pp': dict(t=cut, closed_open=[])})
        answer = direct.run_batch(self.root, batch)
        ids = [row['id'] for row in answer['pp/rows']]
        self.assertIn(target, ids)
        for source, link in zip(sources, links):
            self.assertEqual(exported[source]['status'], 'closed')
            self.assertNotIn(source, ids)
            self.assertIn((link, target), [(d['type'], d['depends_on_id']) for d in exported[source]['dependencies']])
        self.assertEqual(exported[target]['status'], 'open')
        self.assertEqual(exported[target]['dependency_count'], 0)
        self.assertEqual(exported[target]['dependent_count'], expected_count)
        try:
            rows = direct.export_rows(answer, 'pp')
        except ValueError as exc:
            self.fail('Direct project read refused: %s' % exc)
        self.assertCountEqual([r['id'] for r in rows], ids)
        for row in rows:
            self.assertEqual(comparable(row), comparable(exported[row['id']]))

    def test_open_epic_with_omitted_closed_child(self):
        self.check_closed_sources('epic', ['parent-child'], 0)

    def test_open_task_with_omitted_blocking_and_related_sources(self):
        self.check_closed_sources('task', ['blocks', 'related'], 1)


@unittest.skipUnless(sys.platform == 'linux' and helpers.fixture.BD, 'Linux with real bd and dolt')
class ExportContract(helpers.RulesHelpers, unittest.TestCase):
    def test_all_values_and_columns(self):
        import admin
        db = admin.project_metadata_document(self.root, 'pp')['dolt_database']
        sql = 'USE `%s`;\n' % db
        cases, refused = {}, set()
        for table, columns in COLUMNS.items():
            info = list(csv.DictReader(io.StringIO(admin.sql(self.root, sql+'DESCRIBE '+table+';').strip())))
            expected = set(columns) | (set(direct.ISSUE_INTERNAL) if table == 'issues' else set())
            self.assertEqual(expected, {r['Field'] for r in info}, table)
            for col in info:
                if col['Field'] in columns:
                    for value in values(col['Type']):
                        key = 'pp-m%03d' % len(cases)
                        cases[key] = (table, col['Field'], value)
                        # SQL refusals are part of the contract. Empty integers are accepted as zero.
                        if ((value is None and col['Null'] == 'NO')
                                or (col['Field'] == 'depends_on_issue_id' and value is None)
                                or (col['Type'] == 'json' and value == '')
                                or (col['Type'] == 'datetime' and value in ('', '0', '紙'))
                                or (col['Type'].startswith(('int', 'tinyint', 'bigint')) and value == '紙')):
                            refused.add(key)
        for dep in ('parent-child', 'related', 'discovered-from', 'conditional-blocks', 'waits-for',
                    'duplicates', 'supersedes', 'tracks', 'replies-to', 'caused-by', 'validates'):
            cases['pp-m%03d' % len(cases)] = ('dependencies', 'type', dep)
        for field, value in (('waiters', '["sample","紙"]'), ('metadata', '"{}"'), ('payload', '{"a":1}'),
                             ('compaction_level', '3'), ('status', 'closed')):
            cases['pp-m%03d' % len(cases)] = ('issues', field, value)
        # Keep SQL failures separate from rows stored successfully but refused on read.
        direct_refusals = {key for key, (table, field, value) in cases.items()
                           if (table, field) == ('dependencies', 'metadata')
                           and value in ('0', '"紙"', '{"clé":"紙"}', '{"z":1,"a":"<&>"}')}

        def metadata_case(table, value, *, refuse):
            tid = 'pp-m%03d' % len(cases)
            cases[tid] = (table, 'metadata', value)
            if refuse:
                direct_refusals.add(tid)

        for meta in ('{"b":0.0000001,"a":"a  b"}', '[1e15,1.0,0.00001]', '{"aa":1,"b":2}'):
            metadata_case('dependencies', meta, refuse=True)
        for table in ('dependencies', 'issues'):
            metadata_case(table, EXPONENTS, refuse=True)
        self.assertEqual(len(cases), 330)
        self.assertEqual(len(direct_refusals), 9)
        for meta in UNSAFE_DEPENDENCIES:
            metadata_case('dependencies', meta, refuse=True)
        metadata_case('dependencies', SAFE_DEPENDENCY, refuse=False)
        for meta in LARGE_INTEGERS:
            metadata_case('issues', meta, refuse=True)
        for limit in (2**53, -2**53):
            metadata_case('issues', str(limit), refuse=False)
        failures = {}
        queries = [sql, insert('issues', dict(BASE['issues'], id='pp-end'))]
        for tid, (table, column, value) in cases.items():
            data = dict(BASE[table])
            if table != 'issues':
                queries.append(insert('issues', dict(BASE['issues'], id=tid)))
                data['issue_id'] = tid
            if table != 'labels':
                data['id'] = tid
            if column in ('depends_on_wisp_id', 'depends_on_external') and value is not None:
                data['depends_on_issue_id'] = None
            if table == 'dependencies' and column == 'issue_id':
                data['depends_on_issue_id'] = '0'
            data[column] = value
            queries.append(insert(table, data))
            if tid in refused:
                failures[len(queries)+1] = cases[tid]
        # Equal timestamps and reversed targets expose unstable ordering.
        queries.append(insert('issues', dict(BASE['issues'], id='pp-many')))
        for n in range(3):
            target = 'pp-other%d' % n
            queries.append(insert('issues', dict(BASE['issues'], id=target)))
            queries.append(insert('dependencies', dict(BASE['dependencies'], issue_id='pp-many',
                                                       id='edge-%d' % (3-n), depends_on_issue_id=target)))
            queries.append(insert('comments', dict(BASE['comments'], issue_id='pp-many',
                                                   id='comment-%d' % (3-n), text=str(n))))
        argv = direct.dolt_argv(self.root)[:-2] + ['--result-format', 'csv', '--continue']
        seeded = subprocess.run(argv, cwd=self.root, env=admin.environment(self.root),
                                input='\n'.join(queries)+'\n', capture_output=True, text=True, timeout=120)
        errors = [int(line) for line in re.findall(r'^error on line (\d+) for query ', seeded.stderr, re.M)]
        self.assertCountEqual(errors, failures.keys(), (failures, seeded.stderr[:500]))
        self.assertEqual(len(failures), 65)
        batch = direct.build_batch([('pp', db)], {'pp': {'t': '1970-01-01 00:00:00', 'closed_open': []}})
        broken = next(row for row in direct.run_batch(self.root, batch)['pp/rows']
                      if row['compaction_level'] is None)
        failure = self.r.bd('export', '--all')
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn('compaction_level', failure.stderr)
        with self.subTest(case='NULL compaction_level'), self.assertRaises(ValueError):
            direct.export_rows({'pp/rows': [broken]}, 'pp')
        admin.sql(self.root, sql+'UPDATE issues SET compaction_level=0 WHERE compaction_level IS NULL;')
        actual = direct.run_batch(self.root, batch)['pp/rows']
        exported = {r['id']: r for r in self.rows() if r.get('_type', 'issue') == 'issue'}
        self.assertCountEqual([row['id'] for row in actual], exported.keys())
        self.assertEqual(len(cases), 351)
        self.assertEqual(len(actual), 312)
        for task in ('pp-end', 'pp-many'):
            with self.subTest(history=task):
                rows = briefing._direct_history_rows(self.root, 'pp', task)
                self.assertIsNotNone(rows)
                self.assertEqual([comparable(r) for r in rows], [comparable(exported[task])])
        direct_refusals.update(('', '0', '紙'))
        self.assertEqual(len(direct_refusals), 30)
        self.assertTrue(direct_refusals.issubset(exported))
        valid = []
        for row in actual:
            tid = row['id']
            if tid in direct_refusals:
                with self.subTest(case=cases.get(tid, tid)), self.assertRaises(ValueError):
                    direct.export_rows({'pp/rows': [row]}, 'pp')
            else:
                valid.append(row)
        self.assertEqual(len(valid), 282)
        result = direct.export_rows({'pp/rows': valid}, 'pp')
        self.assertCountEqual([r['id'] for r in result], [r['id'] for r in valid])
        for item in result:
            tid = item['id']
            with self.subTest(case=cases.get(tid, tid)):
                for dep in item.get('dependencies', []):
                    status = dep.pop('depends_on_status', None)
                    source = cases.get(tid, ('', ''))[1]
                    if source in ('depends_on_wisp_id', 'depends_on_external') and cases[tid][2] is not None:
                        self.assertIsNone(status)
                    else:
                        self.assertEqual(status, exported.get(dep['depends_on_id'], {}).get('status'))
                self.assertEqual(comparable(item), comparable(exported[tid]))


class RowContract(unittest.TestCase):
    def export(self, **fields):
        issue = dict(BASE['issues'], id='pp-a', status='open', priority=0, issue_type='task',
                     compaction_level=0, _labels=None, _comments=None, _deps=None, _blocking_dependents=0)
        issue.update(fields)
        return direct.export_rows({'pp/rows': [issue]}, 'pp')[0]

    def test_dependency_metadata_refusals(self):
        for raw in (*UNSAFE_DEPENDENCIES, '0', EXPONENTS, '{"a":[{"é":null}]}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.export(_deps=[dict(BASE['dependencies'], metadata=raw)])

    def test_printable_dependency_and_sql_null(self):
        edge = BASE['dependencies']
        dep, = self.export(_deps=[dict(edge, metadata=SAFE_DEPENDENCY)])['dependencies']
        self.assertEqual(dep['metadata'], '{"a":{"x":"<&>"},"z":[" ~",true,false,null]}')
        dep, = self.export(_deps=[dict(edge, metadata=None)])['dependencies']
        self.assertNotIn('metadata', dep)
        dep, = self.export(_deps=[dict(edge, metadata='null')])['dependencies']
        self.assertEqual(dep['metadata'], 'null')

    def test_issue_metadata_integer_boundaries(self):
        safe = {'紙': [2**53, -(2**53), True, False, 1.25, None]}
        self.assertEqual(json.dumps(self.export(metadata=json.dumps(safe))['metadata']), json.dumps(safe))
        for n in (2**53 + 1, -(2**53 + 1)):
            for raw in (str(n), json.dumps({'items': [True, {'value': n}]})):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    self.export(metadata=raw)
        with self.assertRaises(ValueError):
            self.export(metadata=EXPONENTS)

    def test_only_dependency_order_is_ignored(self):
        a, b = {'type': 'blocks'}, {'type': 'related'}
        row = dict(dependencies=[a, a, b], labels=['a', 'b'], comments=[1, 2])
        self.assertEqual(comparable(row), comparable(dict(row, dependencies=[b, a, a])))
        for change in (dict(dependencies=[a, b]), dict(dependencies=[a, b, b]),
                       dict(labels=['b', 'a']), dict(comments=[2, 1])):
            with self.subTest(change=change):
                self.assertNotEqual(comparable(row), comparable(dict(row, **change)))

    def test_non_boolean_integers(self):
        for field in ('ephemeral', 'pinned', 'is_template', 'no_history'):
            for value in (2, -1):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.export(**{field: value})

    def test_non_string_waiter(self):
        for raw in ('["alice",1]', '["alice",null]'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.export(waiters=raw)

    def test_empty_waiters_are_omitted(self):
        self.assertNotIn('waiters', self.export(waiters='[]'))

    def test_two_dependency_targets(self):
        with self.assertRaises(ValueError):
            self.export(_deps=[dict(BASE['dependencies'], depends_on_external='outside')])

    def test_null_compaction_level(self):
        with self.assertRaises(ValueError):
            self.export(compaction_level=None)


@unittest.skipUnless(sys.platform == 'linux', 'History client needs Linux')
class Guards(unittest.TestCase):
    setUp = history.ReaderTests.setUp
    write_config = history.ReaderTests.write_config

    @staticmethod
    def native(event=False, child=False, parents=0, outside=False, duplicate=False):
        lines = history.answer('plain').splitlines(keepends=True)
        issue = json.loads(bytes.fromhex(lines[1].decode()[2:]))
        focus = dict(issue)
        if event:
            issue.update(issue_type='event', _count=0)
        deps = []
        for n in range(parents):
            edge = dict.fromkeys(direct.DEPENDENCY_COLUMNS)
            edge.update(id='edge-%d' % n, issue_id='pp-a', type='parent-child',
                        depends_on_issue_id='pp-parent%d' % n, created_at=issue['created_at'])
            deps.append(edge)
        if outside:
            deps[0]['depends_on_external'] = 'another-project'
        issue['_deps'] = deps
        if duplicate:
            issue['_count'] = 2
            lines.insert(3, lines[3])
        if event:
            lines.pop(3)
        if child:
            focus.update(id='pp-parent0', _count=0)
            lines.insert(2, b'i:' + history.encode(focus) + b'\n')
        lines[1] = b'i:' + history.encode(issue) + b'\n'
        return b''.join(lines)

    def refuse(self, raw, task='pp-a', stderr=b''):
        self.run_sql.return_value = subprocess.CompletedProcess([], 0, raw, stderr)
        run = history.Mock(spec=[], return_value=json.dumps(dict(id=task, title='Export')) + '\n')
        briefing.execute(self.root, self.root, 'pp', 'reader', 'history', [task, '--json'], {}, run)
        run.assert_called_once_with(['export', '--all'])

    def test_one_parent_is_unambiguous(self):
        for child, task in [(False, 'pp-a'), (True, 'pp-parent0')]:
            answer = self.native(event=True, child=child, parents=1)
            rows = briefing._decode_history(answer, 'pp', task, float('inf'))
            self.assertIn(task, [row['id'] for row in rows])

    def test_child_event_with_two_parents(self):
        self.refuse(self.native(event=True, child=True, parents=2), 'pp-parent0')

    def test_focused_event_with_two_parents(self):
        self.refuse(self.native(event=True, parents=2))

    def test_outside_dependency(self):
        self.refuse(self.native(parents=1, outside=True))

    def test_stderr_even_on_success(self):
        self.refuse(history.answer(), stderr=b'query failed')

    def test_no_other_copy_of_client_secret(self):
        with patch('admin.environment', return_value=dict(DOLT_CLI_PASSWORD='sample', EXTRA='sample', OTHER='keep')):
            self.assertIsNotNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
        self.assertEqual(self.run_sql.call_args.kwargs['env'], dict(DOLT_CLI_PASSWORD='sample', OTHER='keep'))

    def test_timeout_after_decode(self):
        with patch.object(briefing, '_decode_history', return_value=[{'id': 'pp-a'}]), \
                patch('briefing.time.monotonic', side_effect=[0, 0, briefing.DIRECT_TASK_READ_SECONDS + 0.01]):
            self.assertIsNone(briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
            self.run_sql.assert_called_once()

    def test_missing_incoming_count_is_not_zero(self):
        lines = history.answer('plain').splitlines(keepends=True)
        issue = json.loads(bytes.fromhex(lines[1].decode()[2:]))
        del issue['_blocking_dependents']
        lines[1] = b'i:' + history.encode(issue) + b'\n'
        self.refuse(b''.join(lines))

    def test_duplicate_comment_id(self):
        self.refuse(self.native(duplicate=True))


@unittest.skipUnless(sys.platform == 'linux', 'The synthetic installation uses Linux')
class Home(unittest.TestCase):
    def test_prepare_creates_an_independent_home(self):
        import tempfile
        import os
        from tools.slow_pages import make_installation as generator
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'synthetic'
            for name in ('bd', 'dolt'):
                (Path(folder)/name).touch()
            with patch.dict(os.environ, ORCHESTRA_BD_BIN=str(Path(folder)/'bd'), HOME=folder), \
                    patch.object(generator, 'checks'), patch('subprocess.run'):
                generator.prepare(root)
            self.assertTrue((root/'home').is_dir())
            self.assertFalse((root/'home').is_symlink())
