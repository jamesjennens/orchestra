"""kittrial-5bb.592 r7: codexrev's REQUEST CHANGES on r6 (01a2436a) and the PM's ruling on SQL literals (23:38Z).

complete-means-complete (MUST, codexrev 2-4):
- a returned row without a usable issue id is refused, never read as no work;
- an index whose closed_open is missing, null, false or '' is no index; a genuine [] stays one;
- the closed-row guard covers each comment's content (id, author, text, created_at), so an in-place edit of an old
  comment changes it.
server-identity-and-batches (MUST, codexrev 1): a project is read directly only on the server the client connects to:
  the registered host must be the installation's own (127.0.0.1) as well as the port.
sql-binding-pm (PM ruling (b)): literals are allow-listed, not bound. The three patterns are ASCII-only; every value
  is validated where it is formatted into the SQL; hostile values are refused before any dolt process starts.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402

INDEX = {'t': '2026-12-04 10:00:00', 'closed_open': []}
#: The fields every row carries (r8 checks them); a test varies only the id.
FIELDS = {'title': 't', 'status': 'open', 'priority': 2, 'issue_type': 'task', 'created_at': '2026-12-04 10:00:00.000000',
          'updated_at': '2026-12-04 10:00:00.000000',
          '_labels': None, '_deps': None, '_comments': None, '_blocking_dependents': 0}


def server_metadata(database, host='127.0.0.1', port='3307'):
    return {'backend': 'dolt', 'dolt_mode': 'server', 'dolt_server_host': host, 'dolt_server_port': port,
            'dolt_server_user': 'root', 'dolt_database': database}


class RowsAndIndex(unittest.TestCase):
    def test_a_row_without_a_usable_issue_id_is_refused(self):
        for row in (dict(FIELDS), dict(FIELDS, id=None), dict(FIELDS, id=''), dict(FIELDS, id=7), dict(FIELDS, id='not an id')):
            with self.subTest(row=row), self.assertRaises(ValueError):
                direct.export_rows({'alpha/rows': [row]}, 'alpha')
        self.assertEqual(['alpha-1'], [r['id'] for r in direct.export_rows({'alpha/rows': [dict(FIELDS, id='alpha-1')]}, 'alpha')])

    def test_the_ids_bd_actually_writes_are_usable(self):
        # Real bd ids found by the real-bd pins: the merge slot every project has is 'pp-merge-slot' (a hyphenated
        # suffix); task ids are '<prefix>-<hash>' and children '<task>.<n>'. Each is a usable id, in a row and as kept.
        for value in ('pp-merge-slot', 'pp-bby', 'kittrial-5bb.592', 'pp-c2i.1.3', 'big-s09553', 'alpha_x-ab-cd.2'):
            with self.subTest(id=value):
                self.assertEqual([value], [r['id'] for r in direct.export_rows({'alpha/rows': [dict(FIELDS, id=value)]}, 'alpha')])
                self.assertIn("'%s'" % value, direct.build_batch([('alpha', 'alpha')], {
                    'alpha': {'t': '2026-12-04 10:00:00', 'closed_open': [value]}}))
        for value in ('pp--x', 'pp-x-', '-pp-x', 'pp-', 'pp-x..1', 'pp-x.a', 'PP-x', 'pp x-1'):
            with self.subTest(refused=value), self.assertRaises(ValueError):
                direct.export_rows({'alpha/rows': [dict(FIELDS, id=value)]}, 'alpha')

    def test_closed_open_must_be_an_array(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        project = Path(tmp.name)
        good = direct.new_index('alpha', '2026-12-04 10:00:00.0', [], {'cn': 0, 'cx': 0, 'ln': 0, 'lx': 0},
                                {'operators': 'o' * 64, 'standards': 's' * 64})
        direct.write_index(project, good)
        self.assertEqual([], direct.read_index(project)['closed_open'])          # a genuine empty array is kept
        for bad in ('missing', None, False, '', 0, {}):
            with self.subTest(closed_open=bad):
                entry = dict(good)
                if bad == 'missing':
                    entry.pop('closed_open')
                else:
                    entry['closed_open'] = bad
                (project / direct.INDEX_NAME).write_text(json.dumps(entry))
                self.assertIsNone(direct.read_index(project))
                with self.assertRaises(ValueError):
                    direct.build_batch([('alpha', 'alpha')], {'alpha': {'t': '2026-12-04 10:00:00', 'closed_open': bad}
                                                              if bad != 'missing' else {'t': '2026-12-04 10:00:00'}})


class TheGuard(unittest.TestCase):
    def test_the_comment_guard_covers_each_comments_content(self):
        sql = direct._guard_query('alpha', 'alpha')
        for column in ('`id`', '`author`', '`text`', '`created_at`'):
            with self.subTest(column=column):
                self.assertIn('c.%s' % column, sql)


@unittest.skipUnless(os.name == 'posix', 'the direct read is Linux-only')
class ServerIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'deployment.private.json').write_text(json.dumps({'password': 'x', 'port': '3307', 'unit': 'none'}))

    def project(self, pid, metadata):
        beads = self.root / 'projects' / pid / '.beads'
        beads.mkdir(parents=True)
        (beads / 'metadata.json').write_text(json.dumps(metadata))

    def test_the_registered_host_must_be_the_one_the_client_connects_to(self):
        self.project('local', server_metadata('local_db'))
        self.assertEqual('local_db', direct.project_database(self.root, 'local'))
        for pid, host in (('other', 'db.example.com'), ('alias', 'localhost'), ('v6', '::1'), ('wild', '0.0.0.0')):
            with self.subTest(host=host):
                self.project(pid, server_metadata(pid + '_db', host=host))
                with self.assertRaises(ValueError):
                    direct.project_database(self.root, pid)
        self.assertEqual('127.0.0.1', direct.LOCAL_SERVER_HOST)
        self.assertIn(direct.LOCAL_SERVER_HOST, direct.dolt_argv(self.root))


class Literals(unittest.TestCase):
    """PM ruling (b): validated literal construction, with its conditions."""

    HOSTILE = ("a'b", 'a\\b', 'a;b', 'a\nb', 'a\x00b', '٣', 'x' * 300)

    def test_the_patterns_are_ascii_only(self):
        import re
        for pattern in (direct.DATABASE_NAME, direct.ISSUE_ID, direct.SECOND):
            with self.subTest(pattern=pattern.pattern):
                self.assertTrue(pattern.flags & re.ASCII)
        self.assertIsNone(direct.SECOND.fullmatch('2026-12-04 1٣:00:00'))        # U+0663, an Arabic-Indic three
        self.assertIn('{1,63}', direct.DATABASE_NAME.pattern)

    def test_hostile_values_are_refused_before_any_dolt_process(self):
        calls = []
        with mock.patch('subprocess.run', side_effect=lambda *a, **k: calls.append(a)):
            for value in self.HOSTILE:
                for where, projects, index in (
                        ('database', [('alpha', value)], {'alpha': INDEX}),
                        ('project', [(value, 'alpha')], {value: INDEX}),
                        ('time', [('alpha', 'alpha')], {'alpha': {'t': value, 'closed_open': []}}),
                        ('kept id', [('alpha', 'alpha')], {'alpha': {'t': INDEX['t'], 'closed_open': [value]}})):
                    with self.subTest(where=where, value=value[:12]):
                        with self.assertRaises(ValueError):
                            direct.build_batch(projects, index)
                        with self.assertRaises(ValueError):
                            direct._project_queries(projects[0][0], projects[0][1], index[projects[0][0]])
                with self.subTest(guard_batch=value[:12]), self.assertRaises(ValueError):
                    direct.build_guard_batch([('alpha', value)])
                with self.subTest(guard_query=value[:12]), self.assertRaises(ValueError):
                    direct._guard_query('alpha', value)
        self.assertEqual([], calls)

    def test_the_module_says_its_literals_are_allow_listed_not_bound(self):
        self.assertIn('literals are allow-listed, not bound, because the dolt CLI has no bound parameters',
                      ' '.join((direct.__doc__ or '').split()))


if __name__ == '__main__':
    unittest.main()
