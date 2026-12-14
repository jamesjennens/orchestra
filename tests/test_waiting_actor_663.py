"""kittrial-5bb.663 (A): a lane-state write names an actor for the roles it can resolve.

``waiting_on`` keeps its role word. Where the record determines exactly one actor, the
checkpoint writer also stores ``waiting_on_actor``: ``coordinator`` from the project's
coordinator set (factored from work.queue), ``reviewer`` from the invited reviewer of the
open review request. ``user`` is never resolved here (ruling Q4). The field and the switch
``waiting_on_actor_writes`` are written only by the writer; with the switch off nothing new
is written. Zero or two-plus candidates warn for one week from the switch's flip, then
refuse. Fixtures only.
"""
import ast
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import admin
import briefing as b
import lane_state
import work
from test_briefing import PROJECT, TASK, checkpoint, rows
from test_lane_state import Writes
from test_http_web import TeamHarness
from waits import _AuthorityResolver

FLIP = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
WEEK_LATER = FLIP + timedelta(days=7)
BEFORE_WEEK = WEEK_LATER - timedelta(seconds=1)
COORD = 'carl'
REVIEWER = 'rory'
TWO = {'coordinator': ['carl', 'olive'], 'reviewer': []}
ONE = {'coordinator': [COORD], 'reviewer': []}
NONE = {'coordinator': [], 'reviewer': []}
WAITING = dict(schema_version=1, task=TASK, state='waiting-on-coordinator', waiting_on='coordinator')
REVIEW_WAIT = dict(schema_version=1, task=TASK, state='waiting-on-review', waiting_on='reviewer')
USER_WAIT = dict(schema_version=1, task=TASK, state='waiting-on-user', waiting_on='user')


class LaneRuleTests(unittest.TestCase):
    def test_coordinator_resolves_to_the_single_candidate(self):
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), ONE, enabled=True, flip_at=FLIP, now=FLIP)
        self.assertEqual(COORD, payload['waiting_on_actor'])
        self.assertEqual([], warnings)

    def test_reviewer_resolves_to_the_single_invited_reviewer(self):
        cands = {'coordinator': [], 'reviewer': [REVIEWER]}
        payload, warnings = lane_state.apply_waiting_on_actor(dict(REVIEW_WAIT), cands, enabled=True,
                                                              flip_at=FLIP, now=FLIP)
        self.assertEqual(REVIEWER, payload['waiting_on_actor'])
        self.assertEqual([], warnings)

    def test_user_is_never_resolved_or_warned_switch_on_or_off(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                payload, warnings = lane_state.apply_waiting_on_actor(dict(USER_WAIT), NONE, enabled=enabled,
                                                                      flip_at=FLIP, now=WEEK_LATER)
                self.assertEqual(dict(USER_WAIT), payload)
                self.assertEqual([], warnings)

    def test_zero_candidates_warn_inside_the_week_for_coordinator_and_reviewer(self):
        for wait in (WAITING, REVIEW_WAIT):
            with self.subTest(waiting_on=wait['waiting_on']):
                payload, warnings = lane_state.apply_waiting_on_actor(dict(wait), NONE, enabled=True,
                                                                      flip_at=FLIP, now=BEFORE_WEEK)
                self.assertNotIn('waiting_on_actor', payload)
                self.assertEqual(1, len(warnings))
                self.assertIn('write waiting_on as', warnings[0])

    def test_zero_candidates_refuse_after_the_week(self):
        for wait in (WAITING, REVIEW_WAIT):
            with self.subTest(waiting_on=wait['waiting_on']):
                with self.assertRaisesRegex(ValueError, 'write waiting_on as'):
                    lane_state.apply_waiting_on_actor(dict(wait), NONE, enabled=True, flip_at=FLIP, now=WEEK_LATER)

    def test_two_candidates_warn_then_refuse(self):
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), TWO, enabled=True, flip_at=FLIP, now=FLIP)
        self.assertNotIn('waiting_on_actor', payload)
        self.assertEqual(1, len(warnings))
        with self.assertRaisesRegex(ValueError, 'write waiting_on as'):
            lane_state.apply_waiting_on_actor(dict(WAITING), TWO, enabled=True, flip_at=FLIP, now=WEEK_LATER)

    def test_the_week_is_measured_from_the_flip_time(self):
        self.assertEqual('warn', lane_state.actor_write_rule(FLIP, FLIP))
        self.assertEqual('warn', lane_state.actor_write_rule(FLIP, BEFORE_WEEK))
        self.assertEqual('refuse', lane_state.actor_write_rule(FLIP, WEEK_LATER))

    def test_an_unreadable_flip_time_never_refuses(self):
        far = FLIP + timedelta(days=400)
        self.assertEqual('warn', lane_state.actor_write_rule(None, far))
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), NONE, enabled=True, flip_at=None, now=far)
        self.assertEqual(1, len(warnings))

    def test_switch_off_writes_no_new_field_and_the_body_is_unchanged(self):
        before = dict(WAITING)
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), ONE, enabled=False, flip_at=FLIP, now=FLIP)
        self.assertEqual(before, payload)
        self.assertEqual([], warnings)
        pinned = (Path(__file__).resolve().parent / 'fixtures' / 'waiting_actor_base_body.txt').read_text(encoding='utf-8')
        self.assertEqual(pinned, lane_state.body(payload, TASK, 'c1', now=FLIP))

    def test_switch_on_keeps_the_role_word_beside_the_field(self):
        payload, _ = lane_state.apply_waiting_on_actor(dict(WAITING), ONE, enabled=True, flip_at=FLIP, now=FLIP)
        self.assertEqual('coordinator', payload['waiting_on'])
        self.assertEqual(COORD, payload['waiting_on_actor'])

    def test_an_actor_id_waiting_on_never_gets_the_field(self):
        named = dict(WAITING, waiting_on='olive')
        self.assertIsNone(lane_state.resolve_waiting_on_actor(named, ONE)[0])
        payload, warnings = lane_state.apply_waiting_on_actor(named, ONE, enabled=True, flip_at=FLIP, now=FLIP)
        self.assertNotIn('waiting_on_actor', payload)
        self.assertEqual([], warnings)

    def test_a_request_carrying_the_field_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'omit it'):
            lane_state.apply_waiting_on_actor(dict(WAITING, waiting_on_actor=COORD), ONE, enabled=True,
                                              flip_at=FLIP, now=FLIP)

    def test_the_reader_accepts_a_record_carrying_the_field(self):
        record = dict(WAITING, checkpoint='c1', waiting_on_actor=COORD)
        self.assertEqual([], lane_state.problems(record, TASK, 'c1', now=FLIP))

    def test_the_reader_refuses_the_field_on_a_non_role_or_a_non_wait(self):
        named = 'waiting_on_actor is refused unless waiting_on is a coordinator or reviewer role word'
        found = lane_state.problems(dict(WAITING, waiting_on='olive', waiting_on_actor=COORD), TASK)
        self.assertTrue(any(named in sentence for sentence in found), found)
        found = lane_state.problems(dict(WAITING, state='working', waiting_on=None, waiting_on_actor=COORD), TASK)
        self.assertTrue(any(named in sentence for sentence in found), found)
        found = lane_state.problems(dict(WAITING, waiting_on_actor='bad id!'), TASK)
        self.assertTrue(any('waiting_on_actor must be an actor id' in sentence for sentence in found), found)

    def test_the_refusal_names_the_write_instead(self):
        self.assertIn('write waiting_on as', lane_state.resolve_waiting_on_actor(dict(WAITING), TWO)[1])
        self.assertIn('OFF', lane_state.ACTOR_WRITE_OFF)
        self.assertIn('older kit', lane_state.ACTOR_WRITE_OFF)


class AdminSwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'deployment.private.json').write_text(json.dumps({'operators': ['ops-1']}), encoding='utf-8')

    def test_the_switch_defaults_off_and_reads_true_only(self):
        self.assertFalse(admin.waiting_on_actor_writes(self.root))
        (self.root / 'deployment.private.json').write_text(json.dumps({'operators': ['ops-1'],
                                                                       'waiting_on_actor_writes': 'yes'}), encoding='utf-8')
        warnings = []
        self.assertFalse(admin.waiting_on_actor_writes(self.root, warnings=warnings))
        self.assertTrue(warnings)

    def test_a_flip_on_writes_the_audit_and_the_flip_time_comes_from_it(self):
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertTrue(result['changed'])
        self.assertTrue(admin.waiting_on_actor_writes(self.root))
        flip = admin.waiting_on_actor_flip_at(self.root)
        audit = json.loads((self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8'))
        self.assertEqual(audit['entries'][-1]['set_at'], flip.isoformat())

    def test_an_on_that_changes_nothing_writes_nothing(self):
        admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        before = (self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8')
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertFalse(result['changed'])
        self.assertEqual(before, (self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8'))

    def test_a_non_operator_cannot_flip_it(self):
        with self.assertRaisesRegex(ValueError, 'operator allowlist'):
            admin.waiting_actor_writes_command(self.root, 'mallory', 'on')
        self.assertFalse(admin.waiting_on_actor_writes(self.root))

    def test_an_off_clears_the_key_and_no_flip_time_remains(self):
        admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        admin.waiting_actor_writes_command(self.root, 'ops-1', 'off')
        self.assertFalse(admin.waiting_on_actor_writes(self.root))
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root))

    def test_an_unreadable_audit_gives_no_flip_time(self):
        admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text('not json', encoding='utf-8')
        warnings = []
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root, warnings=warnings))
        self.assertTrue(warnings)


class BoardAndResolverTests(unittest.TestCase):
    def authority_state(self, coordinators):
        users = {uid: dict(disabled=False) for uid in coordinators}
        memberships = {PROJECT: {uid: 'coordinator' for uid in coordinators}}
        return dict(users=users, memberships=memberships)

    def test_one_coordinator_is_named_by_the_board_and_the_resolver_alike(self):
        state = self.authority_state(['carl'])
        cands = sorted(work.project_coordinators(_AuthorityResolver(PROJECT, authority_state=state), state, PROJECT))
        self.assertEqual(['carl'], cands)
        payload, _ = lane_state.apply_waiting_on_actor(dict(WAITING), {'coordinator': cands, 'reviewer': []},
                                                       enabled=True, flip_at=FLIP, now=FLIP)
        self.assertEqual('carl', payload['waiting_on_actor'])

    def test_two_coordinators_are_two_so_nothing_is_named(self):
        state = self.authority_state(['carl', 'olive'])
        cands = sorted(work.project_coordinators(_AuthorityResolver(PROJECT, authority_state=state), state, PROJECT))
        self.assertEqual(['carl', 'olive'], cands)
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), {'coordinator': cands, 'reviewer': []},
                                                              enabled=True, flip_at=FLIP, now=FLIP)
        self.assertNotIn('waiting_on_actor', payload)
        self.assertEqual(1, len(warnings))

    def test_the_lane_board_calls_the_factored_function(self):
        source = (ROOT / 'work.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        queue = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'queue')
        calls = {node.func.id for node in ast.walk(queue) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        self.assertIn('project_coordinators', calls)


class NativeWriterTests(unittest.TestCase):
    def save(self, data, *, actor_writes=None, now=None, changes=None, run=None):
        store = Writes(data)
        payload = checkpoint(data, lane_state=dict(WAITING), **(changes or {}))
        result = b.save_checkpoint(data, PROJECT, TASK, payload, 'alice/session', run or store.run, now=now,
                                   actor_writes=actor_writes)
        return result, store

    def test_switch_off_native_write_carries_no_new_field(self):
        result, store = self.save(rows(), actor_writes=dict(enabled=False, flip_at=FLIP, coordinators=[COORD]), now=FLIP)
        record = lane_state.parse(store.data[0]['comments'][-1]['text'])
        self.assertNotIn('waiting_on_actor', record)

    def test_switch_on_native_write_stores_the_resolved_actor(self):
        result, store = self.save(rows(), actor_writes=dict(enabled=True, flip_at=FLIP, coordinators=[COORD]), now=FLIP)
        self.assertEqual(COORD, lane_state.parse(store.data[0]['comments'][-1]['text'])['waiting_on_actor'])

    def test_switch_on_zero_coordinators_warns_in_the_answer(self):
        result, _ = self.save(rows(), actor_writes=dict(enabled=True, flip_at=FLIP, coordinators=[]), now=FLIP)
        self.assertTrue(any('write waiting_on as' in w for w in result.get('warnings', [])), result)

    def test_switch_on_zero_coordinators_after_the_week_refuses_before_any_write(self):
        def no_write(_argv):
            raise AssertionError('a refused lane state must not write')
        with self.assertRaisesRegex(ValueError, 'write waiting_on as'):
            self.save(rows(), actor_writes=dict(enabled=True, flip_at=FLIP, coordinators=[]),
                      now=WEEK_LATER, run=no_write)


class HttpWriterTests(TeamHarness):
    """The HTTP checkpoint writer reads the switch from the configured root (fixture only)."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.deploy = Path(self.tmp.name)
        (self.deploy / 'deployment.private.json').write_text(json.dumps({'operators': ['ops-1']}), encoding='utf-8')
        self.backend.waiting_on_actor_root = self.deploy

    def test_http_checkpoint_has_no_field_with_the_switch_off(self):
        self.assertFalse(admin.waiting_on_actor_writes(self.deploy))
        self.claim(self.carl)
        base = self.path('/tasks/%s/checkpoints' % self.task)
        lane = dict(schema_version=1, task=self.task, state='waiting-on-coordinator', waiting_on='coordinator')
        answer = self.request('POST', base, {'previous': None, 'summary': 'Waiting', 'lane_state': lane}, token=self.carl)
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

    def test_http_checkpoint_with_two_candidates_carries_no_field(self):
        # The operator ops-1 and the one owner are two candidates on the board: nothing is named (r2 cx01).
        admin.waiting_actor_writes_command(self.deploy, 'ops-1', 'on')
        self.claim(self.carl)
        base = self.path('/tasks/%s/checkpoints' % self.task)
        lane = dict(schema_version=1, task=self.task, state='waiting-on-coordinator', waiting_on='coordinator')
        answer = self.request('POST', base, {'previous': None, 'summary': 'Waiting', 'lane_state': lane}, token=self.carl)
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])
        self.assertEqual('coordinator', answer.data['checkpoint']['lane_state']['waiting_on'])


class SyntaxTests(unittest.TestCase):
    """kittrial-5bb.663 r3 (authorized edit 663r2-main-36-syntax-test): the kit's rule, tests/test_old_interpreter.py.

    An entry point the kit lists (ADVICE) must read as Python 3.6; a library-only module (MODULES) runs under 3.10+
    and is not held to 3.6 grammar, so work.py (main's := at work.py:1599-1607) and briefing.py, lane_state.py are
    not asserted here. admin.py is an entry point the kit lists, so it is read as 3.6. http_service.py is an entry
    point too; it is NOT asserted in this class, as the r3 brief directs, and it is still read as 3.6 by the kit's
    own test_python_3_6_can_read_each_program, which covers every ENTRY_POINT.
    """
    def test_the_entry_points_this_change_touches_still_read_as_python_3_6(self):
        from test_old_interpreter import ENTRY_POINTS
        for name in ('admin.py', 'endpoint.py'):
            with self.subTest(name=name):
                self.assertIn(name, ENTRY_POINTS)
                ast.parse((ROOT / name).read_text(encoding='utf-8'), feature_version=(3, 6))


if __name__ == '__main__':
    unittest.main()
