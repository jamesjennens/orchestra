"""kittrial-5bb.592 r5: the closed_open_items index (design A', ruling R1-R5 15:33Z).

Per project, a kit file beside the tracker holds what a direct read may trust about CLOSED rows:
- `t`: the database's UTC time when it was computed (V4), and `closed_open`: the closed rows the queue kept then;
- `guard`: the closed rows' comment and label count and BIT_XOR(CRC32) (R2, R3);
- `database`: the project's dolt database (V2);
- `operators` and `standards`: fingerprints of the host inputs that can change a closed row's judgement outside the
  tracker (R3: the deployment's operator list; the .standards register).
A missing, malformed or other-schema file is no index. An index is usable only for the same database and the same
fingerprints; a guard that differs from the batch's is not usable either. Anything not usable sends the project to the
work path, which rebuilds it, and the page says complete:false (R2, PM e).
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402

GUARD = {'cn': 28659, 'cx': 401835957, 'ln': 0, 'lx': 0}


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / 'projects' / 'alpha'
        self.project.mkdir(parents=True)
        (self.root / 'deployment.private.json').write_text(json.dumps({'password': 'x', 'port': '3307', 'unit': 'none',
                                                                       'operators': ['session-operator']}))

    def entry(self, **over):
        fp = direct.context_fingerprint(self.root, self.project)
        value = {'schema': direct.INDEX_SCHEMA, 'database': 'alpha', 't': '2026-12-03 16:00:00',
                 'closed_open': ['alpha-s00001'], 'guard': dict(GUARD), 'operators': fp['operators'],
                 'standards': fp['standards']}
        value.update(over)
        return value

    def test_a_written_index_reads_back(self):
        direct.write_index(self.project, self.entry())
        self.assertEqual(self.entry(), direct.read_index(self.project))

    def test_missing_malformed_or_other_schema_is_no_index(self):
        self.assertIsNone(direct.read_index(self.project))
        (self.project / direct.INDEX_NAME).write_text('{not json')
        self.assertIsNone(direct.read_index(self.project))
        (self.project / direct.INDEX_NAME).write_text(json.dumps(self.entry(schema=99)))
        self.assertIsNone(direct.read_index(self.project))
        (self.project / direct.INDEX_NAME).write_text(json.dumps(self.entry(closed_open=['x; DROP'])))
        self.assertIsNone(direct.read_index(self.project))

    def test_usable_only_for_the_same_database_and_the_same_host_inputs(self):
        fp = direct.context_fingerprint(self.root, self.project)
        built = self.entry()                                   # the index as written before the change below
        self.assertTrue(direct.index_usable(built, 'alpha', fp))
        self.assertFalse(direct.index_usable(built, 'alpha2', fp))
        self.assertFalse(direct.index_usable(None, 'alpha', fp))
        # R3: the operator list changes: the fingerprint changes, and the index is no longer usable.
        (self.root / 'deployment.private.json').write_text(json.dumps({'password': 'x', 'port': '3307', 'unit': 'none',
                                                                       'operators': ['session-operator', 'session-other']}))
        self.assertFalse(direct.index_usable(built, 'alpha', direct.context_fingerprint(self.root, self.project)))

    def test_a_change_to_the_standards_register_changes_the_fingerprint(self):
        before = direct.context_fingerprint(self.root, self.project)['standards']
        signoffs = self.project / '.standards' / 'signoffs'
        signoffs.mkdir(parents=True)
        (signoffs / 'one.json').write_text('{}')
        after = direct.context_fingerprint(self.root, self.project)['standards']
        self.assertNotEqual(before, after)
        (signoffs / 'one.json').write_text('{"changed": true}')
        self.assertNotEqual(after, direct.context_fingerprint(self.root, self.project)['standards'])

    def test_the_guard_must_match_the_batch(self):
        self.assertTrue(direct.guard_matches(self.entry(), [dict(GUARD)]))
        for field in ('cn', 'cx', 'ln', 'lx'):
            with self.subTest(field=field):
                changed = dict(GUARD); changed[field] += 1
                self.assertFalse(direct.guard_matches(self.entry(), [changed]))
        self.assertFalse(direct.guard_matches(self.entry(), []))
        # dolt prints the counts as strings; the comparison is by value.
        self.assertTrue(direct.guard_matches(self.entry(), [{k: str(v) for k, v in GUARD.items()}]))



class Rebuild(unittest.TestCase):
    """A project read the slow way rebuilds its index: the clock and the guard are taken BEFORE the work read (a change
    between them is then re-judged next time, or fails the guard), and the kept closed rows come from that read."""

    def test_the_guard_batch_holds_the_clock_and_each_projects_guard_only(self):
        sql = direct.build_guard_batch([('alpha', 'alpha'), ('beta', 'beta')])
        tags = [line.split("'")[1] for line in sql.split('\n') if line.startswith('SELECT')]
        self.assertEqual(['_/clock', 'alpha/guard', 'beta/guard'], tags)
        self.assertTrue(sql.startswith('START TRANSACTION READ ONLY;'))
        with self.assertRaises(ValueError):
            direct.build_guard_batch([('alpha', 'Al pha')])

    def test_a_new_index_is_readable_and_carries_its_inputs(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        project = Path(tmp.name)
        entry = direct.new_index('alpha', '2026-12-03 16:21:32.147162', ['alpha-s00004'],
                                 {'cn': '3', 'cx': '17', 'ln': '0', 'lx': '0'}, {'operators': 'o' * 64, 'standards': 's' * 64})
        self.assertEqual({'schema': direct.INDEX_SCHEMA, 'database': 'alpha', 't': '2026-12-03 16:21:31',
                          'closed_open': ['alpha-s00004'], 'guard': {'cn': 3, 'cx': 17, 'ln': 0, 'lx': 0},
                          'operators': 'o' * 64, 'standards': 's' * 64}, entry)
        direct.write_index(project, entry)
        self.assertEqual(entry, direct.read_index(project))

if __name__ == '__main__':
    unittest.main()
