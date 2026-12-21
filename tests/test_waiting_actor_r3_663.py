"""kittrial-5bb.663 r3: the fixes for the r2 review (MUSTs F1, F2; SHOULDs F3, F4, F5; NOTES F6, F8).

Fixtures only: temporary roots, fixture rows and the in-process test server. No real deployment, authority,
audit or key file is read. Each class names the r2 finding it pins. Python 3.6 grammar.
A class is marked FAIL-FIRST when it fails on f5a00f4a; a PIN passes there and guards the behaviour a mutant
would break (see REPORT-663-r3.md for the mutant kills).
"""
import json
import sys
import tempfile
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
from test_briefing import checkpoint, rows
from test_endpoint_authority_block import (EndpointHarness, OWNER, COORDINATOR, PROJECT as EP_PROJECT,
                                           TASK as EP_TASK)
from test_http_web import TeamHarness
from test_waiting_actor_r2_663 import config, native, last_lane, ROLE, REVIEW, NOW, DAY, ACTOR
from test_lane_state import Writes

try:
    import endpoint
except ImportError:                                   # fcntl: the endpoint is POSIX only
    endpoint = None

POSIX = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')

NONE = {'coordinator': [], 'reviewer': []}
TASK_ROLE = dict(ROLE, task=EP_TASK)


class TempRoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='r3-663-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def audit_text(self, document):
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text(
            document if isinstance(document, str) else json.dumps(document), encoding='utf-8')

    def entry(self, when=None, **changes):
        base = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1',
                    set_at=(when or NOW - DAY).isoformat(), previous=False)
        base.update(changes)
        return base


# ---------------------------------------------------------------------------------------------------------
# F1 (MUST, lazy membership): the membership snapshot is read only where a waiting_on_actor is resolved.
# FAIL-FIRST for the reads, the no-lane write and the exact retry; PIN for the refusal of a new lane write.
# ---------------------------------------------------------------------------------------------------------

@POSIX
class LazyMembershipTests(EndpointHarness):
    """F1 through endpoint.execute, with the switch ON and http-state.json unreadable."""

    def switch_on(self):
        self.tracker.row.update(assignee=ACTOR, comments=[], status='in_progress')
        self.state['memberships'][EP_PROJECT] = {OWNER: 'contributor', COORDINATOR: 'coordinator'}
        self.save()
        self.deployment(operators=['ops-1'], waiting_on_actor_writes=True)
        entry = dict(schema_version=1, waiting_on_actor_writes=True, set_by='ops-1', previous=False,
                     set_at=(b.utc_now() - DAY).isoformat())
        (self.root / admin.WAITING_ACTOR_AUDIT).write_text(json.dumps(dict(schema_version=1, entries=[entry])),
                                                           encoding='utf-8')
        # The host path reads the membership snapshot from root/http-state.json (no authority config).
        (self.root / 'http-state.json').write_text(json.dumps(self.state), encoding='utf-8')

    def damage_store(self):
        (self.root / 'http-state.json').write_text('{corrupt', encoding='utf-8')

    def run_action(self, action, args, capability=None, attachments=None):
        request = dict(project=EP_PROJECT, actor=ACTOR, action=action, args=args, attachments=attachments or {})
        try:
            return endpoint.execute(self.root, request)
        except ValueError as error:
            return {'returncode': None, 'raised': str(error)}

    def checkpoint_request(self, payload):
        """The (action, args, attachments) the endpoint takes for this payload, as the web service sends it.

        ``previous`` and the activity cursor are read from the task as it is NOW, so a request built now is
        an exact retry only of a request built from the same task state.
        """
        current, _ = b.checkpoints(self.tracker.row)
        payload = dict(payload, task=EP_TASK, previous=str(current[1]['id']) if current else None,
                       activity_cursor=b.activity_cursor(b.snapshot([self.tracker.row], EP_PROJECT, EP_TASK)))
        backend = http_service.EndpointBackend.__new__(http_service.EndpointBackend)
        action, _, args, attachments = backend._command('checkpoints.add', None, EP_PROJECT,
                                                        dict(payload, task_id=EP_TASK))
        return action, args, attachments

    def send(self, built, operation_id):
        action, args, attachments = built
        request = dict(project=EP_PROJECT, actor=ACTOR, action=action, args=args, attachments=attachments,
                       operation_id=operation_id)
        try:
            return endpoint.execute(self.root, request)
        except ValueError as error:
            return {'returncode': None, 'raised': str(error)}

    def test_control_brief_reads_with_a_healthy_store_and_the_switch_on(self):
        self.switch_on()
        answer = self.run_action('brief', [EP_TASK], auth.CAP_READ)
        self.assertEqual(0, answer.get('returncode'), answer)

    def test_brief_history_and_checkpoint_reads_return_0_with_a_damaged_store_and_the_switch_on(self):
        self.switch_on()
        self.damage_store()
        cases = (('brief', [EP_TASK], auth.CAP_READ),
                 ('history', [EP_TASK], auth.CAP_READ),
                 ('checkpoint', [EP_TASK, '--latest'], auth.CAP_CHECKPOINTS),
                 ('checkpoint', [EP_TASK, '--latest', '--provenance'], auth.CAP_CHECKPOINTS),
                 ('checkpoint', [EP_TASK, '--verify'], auth.CAP_CHECKPOINTS),
                 ('checkpoint', [EP_TASK, '--provenance'], auth.CAP_CHECKPOINTS),
                 ('checkpoint', [EP_TASK, '--help'], auth.CAP_CHECKPOINTS))
        for action, args, capability in cases:
            answer = self.run_action(action, args, capability)
            self.assertEqual(0, answer.get('returncode'), (action, args, answer))

    def test_a_plain_checkpoint_without_lane_state_returns_0_with_a_damaged_store(self):
        self.switch_on()
        self.damage_store()
        answer = self.send(self.checkpoint_request(checkpoint(rows())), 'plain-no-lane-1')
        self.assertEqual(0, answer.get('returncode'), answer)
        self.assertEqual(1, len(self.tracker.row['comments']))

    def test_an_exact_retry_returns_0_with_a_damaged_store_and_the_switch_on(self):
        self.switch_on()
        built = self.checkpoint_request(checkpoint(rows(), lane_state=dict(TASK_ROLE)))
        first = self.send(built, 'retry-lane-1')
        self.assertEqual(0, first.get('returncode'), first)
        stored = list(self.tracker.row['comments'])
        self.damage_store()
        # A new operation id, so the retry reaches the checkpoint writer and not the endpoint's operation journal.
        retry = self.send(built, 'retry-lane-2')
        self.assertEqual(0, retry.get('returncode'), retry)
        self.assertEqual(stored, self.tracker.row['comments'])

    def test_a_new_checkpoint_carrying_lane_state_still_refuses_with_a_damaged_store(self):
        self.switch_on()
        self.damage_store()
        answer = self.send(self.checkpoint_request(checkpoint(rows(), lane_state=dict(TASK_ROLE))), 'new-lane-1')
        self.assertNotEqual(0, answer.get('returncode'), answer)
        self.assertEqual([], self.tracker.row['comments'])


# ---------------------------------------------------------------------------------------------------------
# F2 (MUST, in-process revalidate): the resolved record is validated before it is stored. FAIL-FIRST.
# ---------------------------------------------------------------------------------------------------------

class InProcessRevalidateTests(TeamHarness):
    """cx02 on the in-process backend: a resolved actor that is not an actor id is refused, with nothing stored."""

    def setUp(self):
        super().setUp()
        deploy = tempfile.TemporaryDirectory(prefix='r3-663-ip-')
        self.addCleanup(deploy.cleanup)
        self.deploy = Path(deploy.name)

    def switch_on(self, operators):
        flip = datetime.fromtimestamp(self.service._now(), timezone.utc) - timedelta(hours=1)
        config(self.deploy, operators, True, flip)
        self.backend.waiting_on_actor_root = self.deploy

    def post(self, lane):
        self.claim(self.carl)
        base = self.path('/tasks/%s/checkpoints' % self.task)
        return self.request('POST', base, {'previous': None, 'summary': 'Waiting', 'lane_state': lane},
                            token=self.carl)

    def stored(self):
        return len(self.backend.state.get('checkpoints', {}).get(self.task, []))

    def test_a_97_character_sole_operator_is_refused_with_nothing_stored(self):
        self.switch_on(['x' * 97])
        self.service.state['memberships'][self.project][self.ids['olive']] = 'contributor'
        answer = self.post(dict(schema_version=1, task=self.task, state='waiting-on-coordinator',
                                waiting_on='coordinator'))
        self.assertEqual(422, answer.status, answer.data)
        self.assertEqual(0, self.stored())

    def test_a_sole_invited_reviewer_that_is_not_an_actor_id_is_refused_with_nothing_stored(self):
        self.switch_on([])
        self.claim(self.carl)
        contribute = self.contribute(self.carl)
        self.assertEqual(201, contribute.status, contribute.data)
        records = self.backend.state['contributions'][self.task]
        current = [r for r in records if r.get('kind') == 'contribution'][-1]['id']
        records.append(dict(kind='request-review', id='req-bad', contribution_id=current,
                            reviewer='bad reviewer', created_at='2026-12-13T00:00:00Z', actor=self.olive))
        answer = self.post(dict(schema_version=1, task=self.task, state='waiting-on-review', waiting_on='reviewer'))
        self.assertEqual(422, answer.status, answer.data)
        self.assertEqual(0, self.stored())


# ---------------------------------------------------------------------------------------------------------
# F3 (SHOULD, cx09 pins): the write order and the disagreeing-state recovery are both pinned. PIN.
# ---------------------------------------------------------------------------------------------------------

class FlipOrderPins(TempRoot):
    """cx09: an OSError on the deployment write AFTER the audit write; a disagreeing state a retry completes."""

    def test_a_failed_deployment_write_after_the_audit_leaves_the_switch_off_and_a_retry_completes(self):
        config(self.root, ['ops-1'], False)
        real = admin.atomic_private_write

        def fail_the_marker(path, text):
            if Path(path).name == 'deployment.private.json':
                raise OSError('injected: the deployment write fails after the audit')
            return real(path, text)
        with mock.patch.object(admin, 'atomic_private_write', side_effect=fail_the_marker):
            with self.assertRaises(OSError):
                admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertFalse(admin.waiting_on_actor_writes(self.root))
        self.assertTrue((self.root / admin.WAITING_ACTOR_AUDIT).is_file(), 'the audit does not record the attempt')
        audit = json.loads((self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8'))
        self.assertTrue(audit['entries'][-1]['waiting_on_actor_writes'])
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertTrue(result['changed'], result)
        self.assertTrue(result['waiting_on_actor_writes'])
        self.assertTrue(admin.waiting_on_actor_writes(self.root))

    def test_a_disagreeing_on_switch_with_no_audit_is_completed_by_a_retry(self):
        config(self.root, ['ops-1'], True, NOW - DAY)
        (self.root / admin.WAITING_ACTOR_AUDIT).unlink()
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertTrue(result['changed'], result)
        audit = json.loads((self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8'))
        self.assertTrue(audit['entries'][-1]['waiting_on_actor_writes'])
        self.assertEqual('ops-1', audit['entries'][-1]['set_by'])

    def test_a_disagreeing_on_switch_with_an_off_audit_is_completed_by_a_retry(self):
        config(self.root, ['ops-1'], True, NOW - DAY)
        self.audit_text(dict(schema_version=1, entries=[self.entry(NOW - DAY, waiting_on_actor_writes=False,
                                                                   previous=True)]))
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'on')
        self.assertTrue(result['changed'], result)
        audit = json.loads((self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8'))
        self.assertTrue(audit['entries'][-1]['waiting_on_actor_writes'])


# ---------------------------------------------------------------------------------------------------------
# F4 (SHOULD): JSON true is not schema version 1. FAIL-FIRST.
# ---------------------------------------------------------------------------------------------------------

class SchemaTypeTests(TempRoot):
    def test_a_document_with_schema_version_true_is_damaged_with_a_diagnostic(self):
        config(self.root, ['ops-1'], True, NOW - DAY)
        self.audit_text(dict(schema_version=True, entries=[self.entry()]))
        warnings = []
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root, warnings=warnings))
        self.assertTrue(any('damaged' in w for w in warnings), warnings)

    def test_an_entry_with_schema_version_true_is_damaged_with_a_diagnostic(self):
        config(self.root, ['ops-1'], True, NOW - DAY)
        self.audit_text(dict(schema_version=1, entries=[self.entry(schema_version=True)]))
        warnings = []
        self.assertIsNone(admin.waiting_on_actor_flip_at(self.root, warnings=warnings))
        self.assertTrue(any('damaged' in w for w in warnings), warnings)


# ---------------------------------------------------------------------------------------------------------
# F5 (SHOULD): status reads the switch once, and inspects the audit while OFF. FAIL-FIRST.
# ---------------------------------------------------------------------------------------------------------

class StatusTests(TempRoot):
    def test_a_non_boolean_marker_gives_one_warning_in_status(self):
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'operators': ['ops-1'], 'waiting_on_actor_writes': 'yes'}), encoding='utf-8')
        _, warnings = admin.waiting_actor_writes_command(self.root, 'ops-1', 'status')
        matching = [w for w in warnings if 'not true or false' in w]
        self.assertEqual(1, len(matching), warnings)

    def test_status_reports_a_damaged_audit_while_the_switch_is_off(self):
        config(self.root, ['ops-1'], False)
        self.audit_text('{broken')
        _, warnings = admin.waiting_actor_writes_command(self.root, 'ops-1', 'status')
        self.assertTrue(any('audit file' in w and 'no flip time is known' in w for w in warnings), warnings)

    def test_status_reports_an_interrupted_on_flip_while_the_switch_is_off(self):
        config(self.root, ['ops-1'], False)
        self.audit_text(dict(schema_version=1, entries=[self.entry(NOW - DAY)]))
        result, warnings = admin.waiting_actor_writes_command(self.root, 'ops-1', 'status')
        self.assertFalse(result['waiting_on_actor_writes'])
        self.assertTrue(any('disagrees' in w for w in warnings), warnings)


# ---------------------------------------------------------------------------------------------------------
# F6 (NOTE): 'off' when already OFF moves nothing. FAIL-FIRST.
# ---------------------------------------------------------------------------------------------------------

class NoOpOffTests(TempRoot):
    def test_off_when_already_off_leaves_a_damaged_audit_where_it_is(self):
        config(self.root, ['ops-1'], False)
        self.audit_text('{broken')
        result, _ = admin.waiting_actor_writes_command(self.root, 'ops-1', 'off')
        self.assertFalse(result['changed'], result)
        self.assertTrue((self.root / admin.WAITING_ACTOR_AUDIT).is_file(), 'the damaged audit was moved')
        self.assertEqual('{broken', (self.root / admin.WAITING_ACTOR_AUDIT).read_text(encoding='utf-8'))
        asides = [p.name for p in self.root.iterdir() if p.name.startswith(admin.WAITING_ACTOR_AUDIT + '.damaged-')]
        self.assertEqual([], asides)


# ---------------------------------------------------------------------------------------------------------
# F8 (NOTE): one HTTP POST /checkpoints test each for a withdrawn and a closed invitation. PIN.
# ---------------------------------------------------------------------------------------------------------

class InvitationHttpTests(TeamHarness):
    """cx11 end to end: an invitation that is withdrawn, or on a closed task, names no reviewer over HTTP.

    The in-process review route takes only contribute, request-changes, respond, approve and recommend, so the
    invitation (and, for the withdrawn case, its withdraw) is seeded into the backend's canonical records, as the
    F2 tests seed a reviewer. The POST /checkpoints that is tested goes over HTTP.
    """

    def setUp(self):
        super().setUp()
        deploy = tempfile.TemporaryDirectory(prefix='r3-663-http-')
        self.addCleanup(deploy.cleanup)
        self.deploy = Path(deploy.name)
        flip = datetime.fromtimestamp(self.service._now(), timezone.utc) - timedelta(hours=1)
        config(self.deploy, [], True, flip)
        self.backend.waiting_on_actor_root = self.deploy

    def invite(self, withdraw=False):
        self.claim(self.carl)
        contribute = self.contribute(self.carl)
        self.assertEqual(201, contribute.status, contribute.data)
        brief = self.request('GET', self.path('/tasks/%s/brief' % self.task), token=self.olive).data
        cid = brief['review']['contribution']['id']
        records = self.backend.state['contributions'][self.task]
        records.append(dict(kind='request-review', id='req-vera', contribution_id=cid, reviewer='vera',
                            created_at='2026-12-13T00:00:00Z', actor=self.olive))
        if withdraw:
            records.append(dict(kind='withdraw', id='w-1', contribution_id=cid, actor=self.carl,
                                created_at='2026-12-13T01:00:00Z'))

    def post(self, token):
        lane = dict(schema_version=1, task=self.task, state='waiting-on-review', waiting_on='reviewer')
        return self.request('POST', self.path('/tasks/%s/checkpoints' % self.task),
                            {'previous': None, 'summary': 'Waiting', 'lane_state': lane}, token=token)

    def test_a_withdrawn_invitation_names_no_reviewer_over_http(self):
        self.invite(withdraw=True)
        answer = self.post(self.carl)
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

    def test_an_invitation_on_a_closed_task_names_no_reviewer_over_http(self):
        self.invite()
        version = self.request('GET', self.path('/tasks/%s' % self.task), token=self.olive).data
        closed = self.request('PATCH', self.path('/tasks/%s' % self.task),
                              {'status': 'closed', 'version': version['version']}, token=self.olive)
        self.assertEqual(200, closed.status, closed.data)
        answer = self.post(self.carl)
        self.assertEqual(201, answer.status, answer.data)
        self.assertNotIn('waiting_on_actor', answer.data['checkpoint']['lane_state'])

if __name__ == '__main__':
    unittest.main()
