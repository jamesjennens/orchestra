"""kittrial-5bb.650.5 slice S2 (PLAN-6505 sections 3.3 and 9.1, ruling B4 and Q10): recent releases and the count of
the program's decisions an area has not adopted, in the glance view.

The release facts are written by the kit's own release code (``lifecycle.apply_native`` through
test_lifecycle_release's NativeStore, as test_lifecycle_liveness_model does); the fold is checked against
``lifecycle.release_query``, the coordinator pre-flight, on the same rows.
"""
import copy
import sys
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import lifecycle
import program_view
from test_lifecycle_liveness_model import Scenario
from test_lifecycle_release import ACTOR, release_payload

#: The scenario records its facts on 2026-10-01.
DAY_AFTER = datetime(2026, 10, 2, tzinfo=timezone.utc)


class ManyEnvironments(Scenario):
    ENVIRONMENTS = ('production', 'staging', 'qa', 'demo', 'east', 'west')


def needed(name):
    found = getattr(program_view, name, None)
    if found is None:
        raise AssertionError('program_view.%s is not there' % name)
    return found


def releases(rows, now=DAY_AFTER, **kw):
    return needed('glance_releases')(rows, now, **kw)


def live_by_release(scenario, environment):
    """The pre-flight's own answer: {release: live tasks} in one environment."""
    query = release_payload([], operation='read-' + environment, environment=environment,
                            dimension=lifecycle.RELEASE_QUERY)
    found = lifecycle.release_query(query, ACTOR, scenario.store.run)
    return Counter(row['release_id'] for row in found['live_releases'] if row['liveness'] in ('live', 'deployed'))


class ReleaseTests(unittest.TestCase):

    def test_releases_come_from_trusted_deployed_facts_newest_first(self):
        s = Scenario()
        s.run('R1')
        s.run('R2')
        s.run('R1', 'staging')
        found = releases(s.store.rows)
        self.assertEqual([('R1', 'staging'), ('R2', 'production'), ('R1', 'production')],
                         [(r['release_id'], r['environment']) for r in found['items']])
        self.assertEqual(sorted((r['recorded_at'] for r in found['items']), reverse=True),
                         [r['recorded_at'] for r in found['items']])
        self.assertEqual((3, 0, 'ok', None), (found['total'], found['older'], found['state'], found['note']))
        for environment in ('production', 'staging'):
            live = live_by_release(s, environment)
            for row in found['items']:
                if row['environment'] == environment:
                    self.assertEqual(live[row['release_id']], row['live_tasks'], row)

    def test_a_superseded_release_reads_superseded_or_partly_live(self):
        s = Scenario()
        s.run('R1')
        s.run('R2')
        s.run('R3')
        rows = {r['release_id']: r for r in releases(s.store.rows)['items'] if r['environment'] == 'production'}
        live = live_by_release(s, 'production')
        for release, row in rows.items():
            self.assertEqual(live[release], row['live_tasks'], row)
            expected = ('live' if row['live_tasks'] == row['tasks'] else 'partly-live' if row['live_tasks']
                        else 'superseded')
            self.assertEqual(expected, row['liveness'], row)
        self.assertIn(rows['R2']['liveness'], ('partly-live', 'superseded'))

    def test_releases_outside_the_window_are_counted_not_listed(self):
        s = Scenario()
        s.run('R1')
        s.run('R2')
        later = datetime(2026, 10, 20, tzinfo=timezone.utc)
        found = releases(s.store.rows, later)
        self.assertEqual((0, 2, [], 14), (found['total'], found['older'], found['items'], found['window_days']))
        self.assertEqual(2, releases(s.store.rows, later, days=30)['total'])
        self.assertEqual(14, program_view.RELEASES_DAYS)

    def test_at_most_ten_rows_and_the_total_is_whole(self):
        s = ManyEnvironments()
        for environment in ManyEnvironments.ENVIRONMENTS:
            for release in ('R1', 'R2'):
                self.assertIsNone(s.run(release, environment))
        found = releases(s.store.rows)
        self.assertEqual(10, program_view.RELEASE_ROWS_MAX)
        self.assertGreater(found['total'], 10)
        self.assertEqual(10, len(found['items']))
        self.assertEqual(5, program_view.GLANCE_ROWS_MAX)          # the other lists keep five

    def test_an_area_with_no_release_reads_no_releases_recorded(self):
        found = releases(Scenario().store.rows)
        self.assertEqual(('none', 'no releases recorded', 0, []),
                         (found['state'], found['note'], found['total'], found['items']))

    def test_an_untrusted_fact_is_no_release(self):
        s = Scenario()
        s.run('R1')
        rows = copy.deepcopy(s.store.rows)
        before = releases(rows)['items'][0]['tasks']
        task = next(entry['id'] for entry in lifecycle.scoped_evidence(rows, ('deployed',))
                    if any((sc.get('deployed') or {}).get('value') == 'passed' for sc in entry['scopes']))
        row = next(r for r in rows if r.get('id') == task)
        row['labels'] = [label for label in row.get('labels') or [] if not label.startswith('deployed:')]
        self.assertIn('deployed', next(e for e in lifecycle.scoped_evidence(rows, ('deployed',))
                                       if e['id'] == task)['untrusted'])
        after = releases(rows)['items']
        self.assertEqual(before - 1, after[0]['tasks'] if after else 0)

    def test_a_row_carries_no_evidence_and_no_issuer(self):
        s = Scenario()
        s.run('R1')
        for row in releases(s.store.rows)['items']:
            self.assertEqual({'release_id', 'environment', 'recorded_at', 'tasks', 'live_tasks', 'liveness'},
                             set(row))
            self.assertNotIn(ACTOR, str(row))

    def test_an_internal_row_counts_toward_no_release(self):
        # r2, A-04: the task lifecycle route reads ordinary tasks only (web_lifecycle.task_state: no merge slot, no
        # record anchor); the fold now uses the same rule, so an internal row with otherwise qualifying facts adds
        # no task to a release.
        import reserved_comments
        s = Scenario()
        s.run('R1')
        before = releases(s.store.rows)['items'][0]['tasks']
        tasks = [entry['id'] for entry in lifecycle.scoped_evidence(s.store.rows, ('deployed',))
                 if any((sc.get('deployed') or {}).get('value') == 'passed' for sc in entry['scopes'])]
        self.assertGreaterEqual(len(tasks), 2)
        for task, internal in zip(tasks, ('merge-slot', 'record-anchor')):
            rows = copy.deepcopy(s.store.rows)
            row = next(r for r in rows if r.get('id') == task)
            if internal == 'merge-slot':
                row['issue_type'] = 'merge-slot'
            else:
                row['labels'] = list(row.get('labels') or []) + ['reference']
                row['comments'] = list(row.get('comments') or []) + [
                    {'id': 'anchor-%s' % task, 'text': reserved_comments.REFERENCE_ENTRY_PREFIX + '{}'}]
                self.assertTrue(reserved_comments.is_record_anchor(row))
            after = releases(rows)['items']
            self.assertEqual(before - 1, after[0]['tasks'] if after else 0, internal)


class ArgumentTests(unittest.TestCase):

    def test_releases_days_is_taken_once_from_1_to_365(self):
        split = needed('split_glance_args')
        self.assertEqual((['--limit', '5'], None), split(['--limit', '5']))
        self.assertEqual(([], 30), split(['--releases-days', '30']))
        for bad in (['--releases-days', '0'], ['--releases-days', '366'], ['--releases-days', 'x'],
                    ['--releases-days'], ['--releases-days', '7', '--releases-days', '8'], ['--releases-days', '-1']):
            with self.assertRaises(ValueError, msg=bad):
                split(bad)


class DecisionCountTests(unittest.TestCase):
    """The per-area count equals what the full view's decisions section says of that area.

    r2 (CI addendum, 6505A-ci-borrowed-tempdir): the class owns its attestation journals. test_program_decisions'
    module-level J is removed by that module's tearDownModule, so in a whole-suite run it is gone by the time this
    class runs; here J is this class's own directory, and test_program_decisions.J points at it only while the
    class runs (its ``decision`` helper attests into J)."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        from unittest.mock import patch
        import test_program_decisions
        cls._journals = tempfile.TemporaryDirectory()
        cls.J = {name: Path(cls._journals.name) / name for name in test_program_decisions.J}
        for path in cls.J.values():
            path.mkdir()
        cls._own_journals = patch.object(test_program_decisions, 'J', cls.J)
        cls._own_journals.start()

    @classmethod
    def tearDownClass(cls):
        cls._own_journals.stop()
        cls._journals.cleanup()

    def test_decisions_not_adopted_equals_the_full_views_states(self):
        import program_decisions as pd
        from test_program_decisions import COORD, OPS, OWNER, P_COORD, P_OWNER, decision, web_state
        J = self.J
        state = web_state()
        program_rows = [decision('prog-1', P_OWNER, 'Binds: north, south, east', 'Owner-only: yes'),
                        decision('prog-2', P_COORD, 'Binds: north', 'Owner-only: no',
                                 first='Supersedes: decision:prog-0'),
                        decision('prog-0', P_COORD, 'Binds: north', 'Owner-only: no'),
                        decision('prog-4', P_COORD, 'Binds: north, south', 'Owner-only: no'),
                        decision('prog-3', P_COORD, 'No binding at all.')]
        area_rows = {'north': [decision('north-1', OWNER, 'Adopts: decision:prog/prog-1'),
                               decision('north-2', COORD, 'Adopts: decision:prog/prog-0')],
                     'south': []}
        section = pd.decisions_section(program_rows, 'prog', {'north': 'in', 'south': 'in'}, area_rows, state, OPS,
                                       journals=J)
        decided = needed('program_decisions_of')(program_rows, 'prog', state, OPS, J)
        counts = {}
        for area in ('north', 'south'):
            expected = sum(1 for item in section['items']
                           if not item['flags'] and not item['superseded'] and area in item['areas']
                           and item['areas'][area]['state'] != 'adopted')
            counts[area] = expected
            self.assertEqual({'not_adopted': expected},
                             needed('glance_decisions')(decided, 'prog', area, area_rows[area], state, OPS, J))
        # north: prog-1 adopted, prog-0 superseded (not counted), prog-2 superseded-upstream, prog-4 not adopted
        self.assertEqual({'north': 2, 'south': 2}, counts)

if __name__ == '__main__':
    unittest.main()
