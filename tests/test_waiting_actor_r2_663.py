"""kittrial-5bb.663 r2: the waiting_on_actor fixes from the r1 coordinator gate and the codexrev review.

Fixtures only: fixture roots, fixture rows and the in-process test server. No real deployment,
authority or key file is read. Each class names the codexrev finding (cx) or the gate item (m, s)
it pins. Python 3.6 grammar.
"""
import argparse
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import admin
import briefing as b
import http_authority as auth
import http_service
import lane_state
import work
from briefing import _actor_lane
from test_briefing import PROJECT, TASK, checkpoint, rows
from test_lane_state import Writes
from test_http_web import TeamHarness
from test_review_workflow_additive import chain_row
from test_endpoint_authority_block import (EndpointHarness, OWNER, COORDINATOR, PROJECT as EP_PROJECT,
                                           TASK as EP_TASK, session_block, POSIX)

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
ACTOR = 'alice/session'
ROLE = dict(schema_version=1, task=TASK, state='waiting-on-coordinator', waiting_on='coordinator')
REVIEW = dict(ROLE, state='waiting-on-review', waiting_on='reviewer')
WAITING = dict(schema_version=1, task=TASK, state='waiting-on-coordinator', waiting_on='coordinator')
FLIP = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
WEEK_LATER = FLIP + timedelta(days=7)
BEFORE_WEEK = WEEK_LATER - timedelta(seconds=1)
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
NONE = {'coordinator': [], 'reviewer': []}


def config(root, ops, on=False, flip=None):
    """A fixture deployment marker and, when ON, the one-entry audit a flip writes."""
    cfg = {'operators': list(ops)}
    if on:
        cfg['waiting_on_actor_writes'] = True
    (root / 'deployment.private.json').write_text(json.dumps(cfg), encoding='utf-8')
    if on:
        entry = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1', previous=False,
                     set_at=(flip or NOW - DAY).isoformat())
        (root / admin.WAITING_ACTOR_AUDIT).write_text(json.dumps(dict(schema_version=1, entries=[entry])),
                                                      encoding='utf-8')


def native(root, data, payload, store, *, now=None, authority_state=None):
    """The native checkpoint action through briefing.execute, the path the endpoint dispatches to."""
    args = [TASK, '@attachment:0']
    attachments = {'0': {'flag': '--file', 'text': json.dumps(payload)}}
    extra = {} if authority_state is None else {'authority_state': authority_state}
    with mock.patch.object(b, 'exported_rows', return_value=data), \
            mock.patch.object(b, 'utc_now', return_value=now or NOW):
        return json.loads(b.execute(root, root / PROJECT, PROJECT, ACTOR, 'checkpoint', args, attachments,
                                    store.run, **extra))


def last_lane(data):
    return lane_state.parse(data[0]['comments'][-1]['text'])


def board_named(data, ops, authority_state, actor):
    """The lane board's named coordinator for the task: the work read the board serves, over the same rows."""
    store = Writes(data)
    path = Path(tempfile.mkdtemp(prefix='r2-663-board-')) / 'projects' / PROJECT
    path.mkdir(parents=True)
    out = work.execute(path, actor, 'work', [], {}, store.run, operators=list(ops),
                       authority_state=authority_state, rows=data)
    items = [item for item in out.get('items', []) if item.get('task') == TASK]
    return items[0].get('next_actor_id') if items else None


def members(*uids):
    return dict(users={uid: {} for uid in uids}, memberships={PROJECT: {uid: 'coordinator' for uid in uids}})


class FrozenClock(datetime):
    """``datetime`` whose ``now()`` is NOW: the flip's local ``from datetime import datetime`` sees it."""

    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


class TempRoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='r2-663-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class CoordinatorSetTests(TempRoot):
    """cx01 (gate m2): the native writer and the board name the same coordinator for the same state."""

    def write(self, ops, authority_state):
        config(self.root, ops, True)
        data = rows()
        store = Writes(data)
        result = native(self.root, data, checkpoint(data, lane_state=dict(ROLE)), store,
                        authority_state=authority_state)
        return data, result

    def test_operator_and_member_coordinator_is_two_candidates_for_board_and_writer(self):
        state = members('carl')
        data, result = self.write(['ops'], state)
        self.assertIsNone(board_named(data, ['ops'], state, actor='ops'))
        self.assertNotIn('waiting_on_actor', last_lane(data))
        self.assertTrue(any('write waiting_on as' in w for w in result.get('warnings', [])), result)

    def test_member_coordinator_alone_is_named_by_board_and_writer(self):
        state = members('carl')
        data, _ = self.write([], state)
        self.assertEqual('carl', board_named(data, [], state, actor='carl'))
        self.assertEqual('carl', last_lane(data)['waiting_on_actor'])

    def test_operator_alone_is_named_by_board_and_writer(self):
        data, _ = self.write(['ops'], None)
        self.assertEqual('ops', board_named(data, ['ops'], None, actor='ops'))
        self.assertEqual('ops', last_lane(data)['waiting_on_actor'])

    def test_no_candidate_names_nobody_on_board_and_writer(self):
        data, result = self.write([], None)
        self.assertIsNone(board_named(data, [], None, actor='ops'))
        self.assertNotIn('waiting_on_actor', last_lane(data))
        self.assertTrue(result.get('warnings'), result)


class FactoryTests(TeamHarness):
    """m1 (gate) = cx06: the switch reaches the in-process backend built by the production factory."""

    def setUp(self):
        super().setUp()
        deploy = tempfile.TemporaryDirectory(prefix='r2-663-deploy-')
        self.addCleanup(deploy.cleanup)
        self.deploy = Path(deploy.name)

    def factory_server(self, root):
        """A server whose backend is built by http_service.build_backend, as the service's main() builds it."""
        args = argparse.Namespace(backend='inprocess', root=None if root is None else str(root),
                                  actor_namespace='http', endpoint=None, endpoint_python='python3',
                                  endpoint_timeout=150, create_timeout=900)
        backend = http_service.build_backend(self.service, args)
        httpd = http_service.create_server(self.service, backend, host='127.0.0.1', port=0)
        self.port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def stop():
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        self.addCleanup(stop)
        return backend

    def post_checkpoint(self):
        self.claim(self.carl)
        base = self.path('/tasks/%s/checkpoints' % self.task)
        lane = dict(schema_version=1, task=self.task, state='waiting-on-coordinator', waiting_on='coordinator')
        return self.request('POST', base, {'previous': None, 'summary': 'Waiting', 'lane_state': lane},
                            token=self.carl)

    def flip_time(self):
        return datetime.fromtimestamp(self.service._now(), timezone.utc) - DAY

    def test_factory_root_on_names_the_single_candidate(self):
        # No operators and one owner: one candidate. The base factory builds the backend without the root.
        config(self.deploy, [], True, self.flip_time())
        self.factory_server(self.deploy)
        answer = self.post_checkpoint()
        self.assertEqual(201, answer.status, answer.data)
        self.assertEqual(self.ids['olive'], answer.data['checkpoint']['lane_state']['waiting_on_actor'])

    def test_factory_root_on_with_an_operator_and_the_owner_writes_no_field(self):
        config(self.deploy, ['ops-1'], True, self.flip_time())
        self.factory_server(self.deploy)
        answer = self.post_checkpoint()
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

    def test_factory_root_off_writes_no_field(self):
        config(self.deploy, [], False)
        self.factory_server(self.deploy)
        answer = self.post_checkpoint()
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

    def test_factory_without_a_root_is_off_even_when_a_deployment_is_on(self):
        config(self.deploy, [], True, self.flip_time())
        self.factory_server(None)
        answer = self.post_checkpoint()
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

    def test_startup_root_is_the_given_root_for_inprocess_and_endpoint(self):
        # Q1: --root is the root the in-process backend reads; without it there is none.
        self.assertEqual('/fixture/root', http_service.startup_root(
            argparse.Namespace(backend='inprocess', root='/fixture/root')))
        self.assertIsNone(http_service.startup_root(argparse.Namespace(backend='inprocess', root=None)))
        self.assertEqual('/fixture/root', http_service.startup_root(
            argparse.Namespace(backend='endpoint', root='/fixture/root')))


class InProcessCoordinatorSetTests(TeamHarness):
    """cx01 on the in-process writer: operators AND membership, as the board uses them (writer attribute set by hand)."""

    def setUp(self):
        super().setUp()
        deploy = tempfile.TemporaryDirectory(prefix='r2-663-ip-')
        self.addCleanup(deploy.cleanup)
        self.deploy = Path(deploy.name)

    def write_checkpoint(self, operators):
        flip = datetime.fromtimestamp(self.service._now(), timezone.utc) - DAY
        config(self.deploy, operators, True, flip)
        self.backend.waiting_on_actor_root = self.deploy
        self.claim(self.carl)
        base = self.path('/tasks/%s/checkpoints' % self.task)
        lane = dict(schema_version=1, task=self.task, state='waiting-on-coordinator', waiting_on='coordinator')
        return self.request('POST', base, {'previous': None, 'summary': 'Waiting', 'lane_state': lane},
                            token=self.carl)

    def test_owner_and_an_operator_is_two_candidates_and_writes_no_field(self):
        answer = self.write_checkpoint(['ops-1'])
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

    def test_owner_alone_is_the_one_candidate_and_is_named(self):
        answer = self.write_checkpoint([])
        self.assertEqual(201, answer.status, answer.data)
        self.assertEqual(self.ids['olive'], answer.data['checkpoint']['lane_state']['waiting_on_actor'])


class CallerFieldTests(TempRoot):
    """cx03: the field is the writer's alone, with the default signature (actor_writes omitted)."""

    def test_new_checkpoint_refuses_a_caller_supplied_field(self):
        data = rows()
        store = Writes(data)
        payload = checkpoint(data, lane_state=dict(ROLE, waiting_on_actor='client-choice'))
        with self.assertRaises(ValueError):
            b.save_checkpoint(data, PROJECT, TASK, payload, ACTOR, store.run, now=NOW)
        self.assertEqual([], store.calls)

    def test_reconciliation_refuses_a_caller_supplied_field(self):
        data = rows()
        store = Writes(data)
        b.save_checkpoint(data, PROJECT, TASK, checkpoint(data, lane_state=dict(ROLE)), ACTOR, store.run, now=NOW)
        written = len(store.calls)
        again = checkpoint(data, lane_state=dict(ROLE, waiting_on_actor='client-choice'))
        with self.assertRaises(ValueError):
            b.save_checkpoint(data, PROJECT, TASK, again, ACTOR, store.run, now=NOW)
        self.assertEqual(written, len(store.calls))


class ExactRetryTests(TempRoot):
    """cx05: an exact retry of a paired receipt returns the stored result, whatever the policy is now."""

    def first(self, ops, flip):
        """The first write; its payload is kept, because an exact retry is the SAME request again."""
        config(self.root, ops, True, flip)
        data = rows()
        store = Writes(data)
        payload = checkpoint(data, lane_state=dict(ROLE))
        native(self.root, data, payload, store, now=NOW)
        return data, store, payload

    def assert_stored_retry(self, data, store, payload, **kw):
        before = data[0]['comments'][-1]['text']
        count = len(store.calls)
        answer = native(self.root, data, payload, store, **kw)
        self.assertTrue(answer.get('reconciled') or answer.get('lane_state', {}).get('reconciled'), answer)
        self.assertEqual(count, len(store.calls))
        self.assertEqual(before, data[0]['comments'][-1]['text'])

    def test_retry_after_the_operator_changes_returns_the_stored_result(self):
        data, store, payload = self.first(['ops'], NOW - DAY)
        config(self.root, ['someone-else'], True, NOW - DAY)
        self.assert_stored_retry(data, store, payload, now=NOW)

    def test_retry_after_the_switch_goes_off_returns_the_stored_result(self):
        data, store, payload = self.first(['ops'], NOW - DAY)
        config(self.root, ['ops'], False)
        self.assert_stored_retry(data, store, payload, now=NOW)

    def test_retry_after_the_week_with_no_candidate_returns_the_stored_result(self):
        data, store, payload = self.first([], NOW - DAY)
        config(self.root, [], True, NOW - DAY - timedelta(days=7))
        self.assert_stored_retry(data, store, payload, now=NOW)


class AuditDamageTests(TempRoot):
    """cx08: one validator for the audit; a damaged audit stays in warn mode, with a diagnostic."""

    def damaged(self, document, ops=('ops-1',)):
        config(self.root, list(ops), True, NOW - timedelta(days=30))
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text(json.dumps(document), encoding='utf-8')

    def entry(self, when, **changes):
        base = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1', set_at=when.isoformat(),
                    previous=False)
        base.update(changes)
        return base

    def test_schema_999_audit_has_no_flip_time_and_a_diagnostic(self):
        self.damaged(dict(schema_version=999, entries=[self.entry(NOW - timedelta(days=30))]))
        warnings = []
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root, warnings=warnings))
        self.assertTrue(any('audit' in w for w in warnings), warnings)

    def test_an_entry_without_a_schema_version_has_no_flip_time(self):
        entry = self.entry(NOW - timedelta(days=30))
        del entry['schema_version']
        self.damaged(dict(schema_version=1, entries=[entry]))
        warnings = []
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root, warnings=warnings))
        self.assertTrue(warnings)

    def test_marker_on_with_the_last_entry_off_has_no_flip_time_and_says_why(self):
        on = self.entry(NOW - timedelta(days=30))
        off = self.entry(NOW - timedelta(days=2), waiting_on_actor_writes=False, previous=True)
        self.damaged(dict(schema_version=1, entries=[on, off]))
        warnings = []
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root, warnings=warnings))
        self.assertTrue(any('disagrees' in w for w in warnings), warnings)

    def test_a_damaged_audit_keeps_a_native_write_in_warn_mode(self):
        self.damaged(dict(schema_version=999, entries=[self.entry(NOW - timedelta(days=30))]), ops=())
        data = rows()
        store = Writes(data)
        answer = native(self.root, data, checkpoint(data, lane_state=dict(ROLE)), store, now=NOW)
        self.assertTrue(any('write waiting_on as' in w for w in answer.get('warnings', [])), answer)
        self.assertNotIn('waiting_on_actor', last_lane(data))

    def test_status_reports_the_same_diagnostic(self):
        self.damaged(dict(schema_version=999, entries=[self.entry(NOW - timedelta(days=30))]))
        result, warnings = admin.waiting_actor_writes_command(self.root, 'ops-1', 'status')
        self.assertIsNone(result['flip_at'])
        self.assertTrue(warnings)


class FlipClockTests(unittest.TestCase):
    """cx10: silent before a known future flip; no overflow at 9999-12-31; warn, then refuse after 7 days."""

    def test_a_known_future_flip_is_silent(self):
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), NONE, enabled=True,
                                                              flip_at=NOW + timedelta(days=12), now=NOW)
        self.assertEqual([], warnings)
        self.assertNotIn('waiting_on_actor', payload)

    def test_a_flip_on_9999_12_31_does_not_overflow(self):
        flip = datetime(9999, 12, 31, 23, 0, tzinfo=timezone.utc)
        payload, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), NONE, enabled=True, flip_at=flip, now=NOW)
        self.assertEqual([], warnings)

    def test_one_second_before_the_week_warns_and_the_week_refuses(self):
        self.assertEqual('warn', lane_state.actor_write_rule(FLIP, BEFORE_WEEK))
        self.assertEqual('refuse', lane_state.actor_write_rule(FLIP, WEEK_LATER))
        _, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), NONE, enabled=True, flip_at=FLIP, now=BEFORE_WEEK)
        self.assertEqual(1, len(warnings))

    def test_an_unknown_flip_warns_and_never_refuses(self):
        far = FLIP + timedelta(days=400)
        self.assertEqual('warn', lane_state.actor_write_rule(None, far))
        _, warnings = lane_state.apply_waiting_on_actor(dict(WAITING), NONE, enabled=True, flip_at=None, now=far)
        self.assertEqual(1, len(warnings))


class InvitationTests(unittest.TestCase):
    """cx11: a withdrawn or a closed invitation names nobody; the two derivations agree for one chain."""

    def records(self, *extra):
        request = dict(kind='request-review', id='r1', contribution_id='c1', reviewer='invite-a',
                       created_at='2026-12-01T00:00:00Z', actor='alice/session')
        return [request] + list(extra)

    def test_in_process_withdraw_clears_the_open_invitation(self):
        withdraw = dict(kind='withdraw', id='w1', contribution_id='c1', actor='alice/session',
                        created_at='2026-12-02T00:00:00Z')
        self.assertEqual([], http_service.InProcessBackend._attention_invitations(self.records(withdraw), 'c1'))

    def test_in_process_closed_task_names_no_reviewer(self):
        self.assertEqual([], http_service.InProcessBackend._attention_invitations(self.records(), 'c1', closed=True))

    def test_in_process_and_native_derivations_name_the_same_reviewer_for_one_chain(self):
        from review_workflow import project
        in_process = http_service.InProcessBackend._attention_invitations(self.records(), 'c1')
        native_view = project(chain_row(TASK, 'invite-a', ACTOR, request=True), operators=['ops'])
        self.assertEqual(['invite-a'], [item['reviewer'] for item in in_process])
        self.assertEqual(['invite-a'], [item['reviewer'] for item in native_view['pending_review_requests']])

    def test_native_closed_task_writes_no_reviewer_field(self):
        issue = chain_row(TASK, 'invite-a', ACTOR, request=True)
        issue['status'] = 'closed'
        actor_writes = dict(enabled=True, operators=['ops'], coordinators=[], flip_at=NOW - DAY)
        lane, _ = _actor_lane(dict(REVIEW), actor_writes, issue, NOW)
        self.assertNotIn('waiting_on_actor', lane)


class PinTests(TempRoot):
    """cx12 (pins for the surviving mutants) and the pinned base body the r1 line-102 assertion is replaced by."""

    def test_on_off_on_uses_the_last_on_time(self):
        first, off, last = NOW - timedelta(days=30), NOW - timedelta(days=20), NOW - timedelta(days=2)
        entries = [self.entry(first), self.entry(off, waiting_on_actor_writes=False, previous=True),
                   self.entry(last)]
        config(self.root, ['ops-1'], True, last)
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text(json.dumps(dict(schema_version=1, entries=entries)),
                                                           encoding='utf-8')
        self.assertEqual(last, admin.waiting_on_actor_flip_at(self.root))

    def entry(self, when, **changes):
        base = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1', set_at=when.isoformat(),
                    previous=False)
        base.update(changes)
        return base

    def test_a_native_checkpoint_from_a_real_review_chain_names_the_invited_reviewer(self):
        config(self.root, ['ops'], True, NOW - DAY)
        data = [chain_row(TASK, 'invite-a', ACTOR, request=True)]
        store = Writes(data)
        native(self.root, data, checkpoint(data, lane_state=dict(REVIEW)), store, now=NOW)
        self.assertEqual('invite-a', last_lane(data)['waiting_on_actor'])

    def test_switch_off_body_is_the_pinned_base_body(self):
        pinned = (FIXTURES / 'waiting_actor_base_body.txt').read_text(encoding='utf-8')
        self.assertEqual(pinned, lane_state.body(dict(WAITING), TASK, 'c1', now=FLIP))


class FlipRecoveryTests(TempRoot):
    """cx09: an interrupted flip is completed by a retry under the deployment lock; no past time is invented."""

    def test_an_interrupted_flip_is_completed_by_a_retry(self):
        config(self.root, ['ops-1'], False)
        real = admin.atomic_private_write

        def fail_the_audit(path, text):
            if Path(path).name == admin.WAITING_ACTOR_AUDIT:
                raise OSError('injected: the audit write fails')
            return real(path, text)
        with mock.patch.object(admin, 'atomic_private_write', side_effect=fail_the_audit):
            with self.assertRaises(OSError):
                admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        status, warnings = admin.waiting_actor_writes_command(self.root, 'ops-1', 'status')
        self.assertTrue(status['waiting_on_actor_writes'] is False or warnings, status)
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertTrue(result['waiting_on_actor_writes'])
        self.assertIsNotNone(result['flip_at'])
        self.assertLessEqual(lane_state.parse_moment(result['flip_at'], 'flip_at'), datetime.now(timezone.utc))

    def test_two_damaged_audits_in_one_second_are_both_kept(self):
        # The clock is frozen for the flip, so both damaged copies carry the same UTC second.
        config(self.root, ['ops-1'], True, NOW - DAY)
        stamp = NOW.strftime('%Y%m%dT%H%M%SZ')
        existing = self.root / ('%s.damaged-%s' % (admin.WAITING_ACTOR_AUDIT, stamp))
        existing.write_text('kept earlier', encoding='utf-8')
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text('not json', encoding='utf-8')
        with mock.patch('datetime.datetime', FrozenClock):
            admin.waiting_actor_writes_command(self.root, 'ops-1', 'off')
        self.assertEqual('kept earlier', existing.read_text(encoding='utf-8'))
        asides = [p.name for p in self.root.iterdir() if p.name.startswith(admin.WAITING_ACTOR_AUDIT + '.damaged-')]
        self.assertEqual(2, len(asides), asides)

    def test_a_leftover_temporary_of_the_audit_is_removed(self):
        leftover = self.root / ('.%s.ab12cd34' % admin.WAITING_ACTOR_AUDIT)
        leftover.write_text('half written', encoding='utf-8')
        self.assertIn(leftover.name, admin.remove_private_write_leftovers(self.root))
        self.assertFalse(leftover.exists())


class HelpAndNoteTests(TempRoot):
    """cx13 (generated help and template) and cx04 (the documented OFF limit)."""

    def test_generated_checkpoint_help_says_to_write_the_actor_id(self):
        text = json.dumps(b.help_notes('checkpoint')) + json.dumps(b.help_limits('checkpoint'))
        self.assertIn('write the actor id', text)

    def test_the_checkpoint_template_says_it_too(self):
        template = (ROOT / 'templates' / 'CHECKPOINT.md').read_text(encoding='utf-8')
        self.assertIn('write the actor id', template)

    def test_the_off_message_states_the_one_minute_wait(self):
        config(self.root, ['ops-1'], True, NOW - DAY)
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'off')
        self.assertIn('one minute', result['note'])
        status, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'status')
        self.assertIn('one minute', status['note'])


@POSIX
class ValidationBeforeWriteTests(EndpointHarness):
    """cx02: a refusal after the first comment leaves half a checkpoint. Validate before the first write."""

    def test_native_long_operator_is_refused_before_any_comment(self):
        tmp = tempfile.TemporaryDirectory(prefix='r2-663-long-')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config(root, ['x' * 97], True, NOW - DAY)
        data = rows()
        store = Writes(data)
        with self.assertRaises(ValueError):
            native(root, data, checkpoint(data, lane_state=dict(ROLE)), store, now=NOW)
        self.assertEqual([], store.calls)

    def test_endpoint_long_operator_leaves_no_half_checkpoint_and_no_unknown_operation(self):
        self.tracker.row.update(assignee=OWNER, comments=[], status='in_progress')
        self.state['memberships'][EP_PROJECT] = {OWNER: 'contributor'}
        self.save()
        self.deployment(operators=['x' * 97], waiting_on_actor_writes=True)
        entry = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1', previous=False,
                     set_at=(b.utc_now() - DAY).isoformat())
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text(json.dumps(dict(schema_version=1, entries=[entry])),
                                                           encoding='utf-8')
        data = [self.tracker.row]
        payload = checkpoint(rows(), lane_state=dict(ROLE, task=EP_TASK))  # the one candidate is the long operator
        current, _ = b.checkpoints(data[0])
        payload.update(task=EP_TASK, previous=str(current[1]['id']) if current else None,
                       activity_cursor=b.activity_cursor(b.snapshot(data, EP_PROJECT, EP_TASK)))
        backend = http_service.EndpointBackend.__new__(http_service.EndpointBackend)
        action, _, args, attachments = backend._command('checkpoints.add', None, EP_PROJECT,
                                                        dict(payload, task_id=EP_TASK))
        request = dict(project=EP_PROJECT, actor=OWNER, action=action, args=args, attachments=attachments,
                       operation_id='cp-long-1')
        try:
            answer = self.web(request, session_block(OWNER, auth.CAP_CHECKPOINTS))
            refused = answer.get('returncode') != 0
            detail = answer
        except ValueError as error:
            refused = True
            detail = str(error)
        self.assertTrue(refused, detail)
        self.assertNotIn('no password', str(detail))
        self.assertEqual([], self.tracker.row['comments'])
        journal = auth.journal_path(self.root / 'projects' / EP_PROJECT)
        if journal.exists():
            import sqlite3
            with sqlite3.connect(str(journal)) as conn:
                states = [row[0] for row in conn.execute('select state from operations')]
            self.assertNotIn('unknown', states)



@POSIX
class EndpointCoordinatorSetTests(EndpointHarness):
    """cx01 end to end through endpoint.execute: the endpoint gives the writer the membership the board reads."""

    def checkpoint_as_owner(self, operators, members):
        self.tracker.row.update(assignee=OWNER, comments=[], status='in_progress')
        self.state['memberships'][EP_PROJECT] = members
        self.save()
        self.deployment(operators=operators, waiting_on_actor_writes=True)
        entry = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1', previous=False,
                     set_at=(NOW - DAY).isoformat())
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text(json.dumps(dict(schema_version=1, entries=[entry])),
                                                           encoding='utf-8')
        data = [self.tracker.row]
        payload = checkpoint(rows(), lane_state=dict(ROLE, task=EP_TASK))
        current, _ = b.checkpoints(data[0])
        payload.update(task=EP_TASK, previous=str(current[1]['id']) if current else None,
                       activity_cursor=b.activity_cursor(b.snapshot(data, EP_PROJECT, EP_TASK)))
        backend = http_service.EndpointBackend.__new__(http_service.EndpointBackend)
        action, _, args, attachments = backend._command('checkpoints.add', None, EP_PROJECT,
                                                        dict(payload, task_id=EP_TASK))
        request = dict(project=EP_PROJECT, actor=OWNER, action=action, args=args, attachments=attachments,
                       operation_id='cp-cx01-%d' % len(members))
        with mock.patch.object(b, 'utc_now', return_value=NOW):
            return json.loads(self.web(request, session_block(OWNER, auth.CAP_CHECKPOINTS))['stdout'])

    def test_operator_and_member_coordinator_name_nobody_through_endpoint(self):
        answer = self.checkpoint_as_owner(['ops'], {OWNER: 'contributor', COORDINATOR: 'coordinator'})
        self.assertNotIn('waiting_on_actor', lane_state.parse(self.tracker.row['comments'][-1]['text']))
        self.assertTrue(any('write waiting_on as' in w for w in answer.get('warnings', [])), answer)

    def test_member_coordinator_alone_is_named_through_endpoint(self):
        self.checkpoint_as_owner([], {OWNER: 'contributor', COORDINATOR: 'coordinator'})
        self.assertEqual(COORDINATOR, lane_state.parse(self.tracker.row['comments'][-1]['text'])['waiting_on_actor'])


class NativeWithdrawnTests(TempRoot):
    """cx11 on the native writer: a withdrawn invitation names nobody (the canonical projection clears it)."""

    def test_native_withdrawn_invitation_names_nobody(self):
        import review_workflow as rw
        config(self.root, ['ops'], True, NOW - DAY)
        data = [chain_row(TASK, 'invite-a', ACTOR, request=True)]
        withdraw = dict(schema_version=1, operation='withdraw', operation_id='w-1', task=TASK, previous='2',
                        contribution='1', reason='Re-scoped')
        data[0]['comments'].append(dict(id='3', text=rw.PREFIX + json.dumps(withdraw), author=ACTOR,
                                        created_at='2026-09-16T00:00:00Z'))
        store = Writes(data)
        native(self.root, data, checkpoint(data, lane_state=dict(REVIEW)), store, now=NOW)
        self.assertNotIn('waiting_on_actor', last_lane(data))


class OperationsGuideTests(unittest.TestCase):
    """The rollback limit and the switch are written where the operator reads them (kittrial-5bb.663 r2 Q2)."""

    def test_the_operations_guide_describes_the_switch_and_the_one_minute_wait(self):
        guide = ' '.join((ROOT / 'docs' / 'OPERATIONS.md').read_text(encoding='utf-8').split())
        self.assertIn('waiting_on_actor_writes', guide)
        self.assertIn('After OFF, wait one minute before any rollback', guide)


if __name__ == '__main__':
    unittest.main()
