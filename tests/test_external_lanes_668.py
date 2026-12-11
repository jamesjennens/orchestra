"""kittrial-5bb.668: the operator-kept list of external file-route lanes (the PM's Q3, 2026-12-06 06:37Z).

One project file, external-lanes.json: {"schema_version": 1, "lanes": {NAME: {"vendor": V, "model_family": F}},
"audit": [...]}. Only an operator on the deployment allowlist changes it (`admin.py external-lanes`), and every change
is logged in its audit. A missing file is an empty list; a malformed one fails closed (LanesUnreadable).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import admin  # noqa: E402
import external_lanes as lanes  # noqa: E402

OPERATOR = 'ops'


class TheList(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)

    def write(self, document):
        (self.project / lanes.FILE).write_text(json.dumps(document), encoding='utf-8')

    def test_an_absent_file_is_an_empty_list(self):
        self.assertEqual({}, lanes.load(self.project))

    def test_a_listed_lane_is_found_and_an_unknown_one_names_the_operator_action(self):
        self.write({'schema_version': 1, 'lanes': {'fablerev': {'vendor': 'anthropic', 'model_family': 'fable'}},
                    'audit': []})
        listed = lanes.load(self.project)
        self.assertEqual({'lane': 'fablerev', 'vendor': 'anthropic', 'model_family': 'fable'},
                         lanes.lookup(listed, 'fablerev'))
        with self.assertRaises(lanes.UnknownLane) as caught:
            lanes.lookup(listed, 'zcbuild')
        self.assertIn('an operator must add it', str(caught.exception))
        self.assertIn('external-lanes', str(caught.exception))

    def test_a_lane_named_twice_fails_closed(self):
        # r2 (Neon 1): a bare json.loads let the LAST duplicate win, so a second 'zcbuild' could name another vendor.
        (self.project / lanes.FILE).write_text(
            '{"schema_version": 1, "audit": [], "lanes": {"zcbuild": {"vendor": "zai", "model_family": "glm"}, '
            '"zcbuild": {"vendor": "google", "model_family": "gemini"}}}', encoding='utf-8')
        with self.assertRaises(lanes.LanesUnreadable):
            lanes.load(self.project)
        self.assertIn('record_json', (ROOT / 'external_lanes.py').read_text(encoding='utf-8'))

    def test_a_deeply_nested_list_fails_closed(self):
        # r2 (combined RC, lane-list-parse): a list nested ~200000 deep raised RecursionError through the review write.
        (self.project / lanes.FILE).write_text('{"schema_version": 1, "audit": [], "lanes": ' + '[' * 200000 +
                                               ']' * 200000 + '}', encoding='utf-8')
        with self.assertRaises(lanes.LanesUnreadable):
            lanes.load(self.project)

    def test_a_malformed_list_fails_closed(self):
        for bad in ('{', '[]', json.dumps({'schema_version': 2, 'lanes': {}, 'audit': []}),
                    json.dumps({'schema_version': 1, 'lanes': [], 'audit': []}),
                    json.dumps({'schema_version': 1, 'lanes': {'Bad Name': {'vendor': 'x', 'model_family': 'y'}},
                                'audit': []}),
                    json.dumps({'schema_version': 1, 'lanes': {'ok': {'vendor': 'x'}}, 'audit': []}),
                    json.dumps({'schema_version': 1, 'lanes': {'ok': {'vendor': 'X Y', 'model_family': 'y'}},
                                'audit': []}),
                    json.dumps({'schema_version': 1, 'lanes': {}})):
            with self.subTest(text=bad[:60]):
                (self.project / lanes.FILE).write_text(bad, encoding='utf-8')
                with self.assertRaises(lanes.LanesUnreadable):
                    lanes.load(self.project)


class TheCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'deployment.private.json').write_text(json.dumps({'operators': [OPERATOR]}), encoding='utf-8')
        self.project = self.root / 'projects' / 'demo'
        self.project.mkdir(parents=True)

    def run_command(self, action, actor=OPERATOR, **values):
        return admin.external_lanes_command(self.root, 'demo', action, actor=actor, **values)

    def test_set_and_remove_are_logged_with_before_and_after(self):
        self.run_command('set', name='fablerev', vendor='anthropic', model_family='fable')
        self.run_command('set', name='fablerev', vendor='anthropic', model_family='fable-2')
        self.run_command('remove', name='fablerev')
        document = json.loads((self.project / lanes.FILE).read_text())
        self.assertEqual({}, document['lanes'])
        self.assertEqual(['set', 'set', 'remove'], [entry['action'] for entry in document['audit']])
        self.assertEqual([OPERATOR] * 3, [entry['actor'] for entry in document['audit']])
        self.assertIsNone(document['audit'][0]['before'])
        self.assertEqual({'vendor': 'anthropic', 'model_family': 'fable'}, document['audit'][1]['before'])
        self.assertEqual({'vendor': 'anthropic', 'model_family': 'fable-2'}, document['audit'][1]['after'])
        self.assertIsNone(document['audit'][2]['after'])
        self.assertTrue(all(entry.get('at') for entry in document['audit']))

    def test_list_reads_and_changes_nothing(self):
        self.run_command('set', name='agyim', vendor='google', model_family='gemini')
        before = (self.project / lanes.FILE).read_bytes()
        listed = self.run_command('list')
        self.assertEqual({'agyim': {'vendor': 'google', 'model_family': 'gemini'}}, listed['lanes'])
        self.assertEqual(before, (self.project / lanes.FILE).read_bytes())

    def test_only_an_operator_changes_the_list(self):
        with self.assertRaises(ValueError):
            self.run_command('set', actor='someone', name='fablerev', vendor='anthropic', model_family='fable')
        self.assertFalse((self.project / lanes.FILE).exists())

    def test_bad_values_and_removing_an_unknown_lane_are_refused(self):
        for values in ({'name': 'Bad Name', 'vendor': 'x', 'model_family': 'y'},
                       {'name': 'ok', 'vendor': 'X Y', 'model_family': 'y'},
                       {'name': 'ok', 'vendor': 'x', 'model_family': None}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.run_command('set', **values)
        with self.assertRaises(ValueError):
            self.run_command('remove', name='nothere')


class TheSetting(unittest.TestCase):
    """external_builder_contributions: OFF by default; flipped only by an operator, every flip audited."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'deployment.private.json').write_text(json.dumps({'operators': [OPERATOR]}), encoding='utf-8')

    def test_off_by_default_and_a_malformed_value_reads_off_with_a_warning(self):
        self.assertFalse(admin.external_builder_contributions(self.root))
        (self.root / 'deployment.private.json').write_text(json.dumps({'operators': [OPERATOR],
                                                                       'external_builder_contributions': 'yes'}))
        warnings = []
        self.assertFalse(admin.external_builder_contributions(self.root, warnings=warnings))
        self.assertTrue(warnings)

    def test_an_operator_flips_it_and_each_flip_is_audited(self):
        self.assertTrue(admin.external_builder_switch(self.root, 'on', OPERATOR)['changed'])
        self.assertTrue(admin.external_builder_contributions(self.root))
        self.assertFalse(admin.external_builder_switch(self.root, 'on', OPERATOR)['changed'])   # no change, no entry
        admin.external_builder_switch(self.root, 'off', OPERATOR)
        self.assertFalse(admin.external_builder_contributions(self.root))
        audit = json.loads((self.root / 'deployment.private.json').read_text())['external_builder_contributions_audit']
        self.assertEqual([(False, True), (True, False)], [(e['previous'], e['enabled']) for e in audit])
        self.assertEqual({OPERATOR}, {e['actor'] for e in audit})

    def test_only_an_operator_flips_it(self):
        with self.assertRaises(ValueError):
            admin.external_builder_switch(self.root, 'on', 'someone')
        self.assertFalse(admin.external_builder_contributions(self.root))

if __name__ == '__main__':
    unittest.main()
