"""kittrial-5bb.664 (B): ``GET /v1/me/owed`` and the ``owed`` action list the tasks whose move points at the caller.

Plan r2 (REPORT-664-plan-r2.md) with the PM's rulings Q11-Q13 and conditions C2-C5. The owed set is
the wait half (``waiting --on-me``, with the Q1 precedence when ``waiting_on_actor`` is present) plus
the named-move half (every open task whose move names the caller, skipped when the task has an open
wait: the lane state decides, Q1). Fixtures only.
"""
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import admin
import http_service
import lane_state
import waits
import work
from http_auth import HttpError
from requirements import canonical_bytes
from test_http_web import TeamHarness
from test_http_agents import AgentHarness
from test_waits import BASE_NOW, LANE_A, LANE_B, COORD, PROJECT, add_checkpoint, add_lane_state, default_reg, make_task

CALLER_KEYS = frozenset(['episode_id', 'task', 'actor', 'source', 'state', 'waiting_on', 'started_at',
                         'age_seconds', 'expect_by', 'overdue'])


def iso(when):
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


class OwedSortAndDueUnits(unittest.TestCase):
    """Q3, Q4, Q5: the age stamp, the due, and the order (pure helpers in work.py)."""

    def test_sort_is_oldest_first_then_project_and_task_with_nulls_last(self):
        items = [dict(project='b', task='2', since=None),
                 dict(project='a', task='9', since='2026-12-14T10:00:00Z'),
                 dict(project='a', task='1', since='2026-12-14T08:00:00Z'),
                 dict(project='a', task='0', since='2026-12-14T08:00:00Z')]
        ordered = sorted(items, key=work.owed_sort_key)
        self.assertEqual([('a', '0'), ('a', '1'), ('a', '9'), ('b', '2')],
                         [(item['project'], item['task']) for item in ordered])

    def test_due_is_the_earlier_of_expect_by_and_the_move_due_at(self):
        self.assertEqual('2026-12-14T09:00:00Z', work.owed_due('2026-12-14T09:00:00Z', '2026-12-14T11:00:00Z'))
        self.assertEqual('2026-12-14T09:00:00Z', work.owed_due(None, '2026-12-14T09:00:00Z'))
        self.assertIsNone(work.owed_due(None, None))

    def test_age_stamp_is_the_wait_start_else_the_move_timestamp_else_none(self):
        self.assertEqual('2026-12-14T07:00:00Z', work.owed_stamp('2026-12-14T07:00:00Z', '2026-12-14T06:00:00Z'))
        self.assertEqual('2026-12-14T06:00:00Z', work.owed_stamp(None, '2026-12-14T06:00:00Z'))
        self.assertIsNone(work.owed_stamp(None, None))


class OwedWaitHalfUnits(unittest.TestCase):
    """Q1 and Q11 at the reader: ``waiting --on-me`` lists by the lane's own actor when the field is present."""

    def wait_rows(self, waiting_on_actor=None, waiting_on='coordinator', cid='cp1'):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-owed', LANE_A, created_at=t0)
        add_checkpoint(row, cid, t0)
        changes = dict(waiting_on=waiting_on)
        if waiting_on_actor is not None:
            changes['waiting_on_actor'] = waiting_on_actor
        add_lane_state(row, 'ls-' + cid, cid, t0, **changes)
        return [row]

    def on_me(self, rows, actor):
        return waits.read(rows, actor, default_reg(), ['--on-me'], now=BASE_NOW, operators=[COORD],
                          project=PROJECT)['items']

    def test_T11_lane_naming_another_actor_overrides_the_role_word_addressee(self):
        # Q1 and Q11(i): the lane names LANE_B, the caller COORD is a current coordinator, so is_addressee
        # says yes. With the field present the lane decides, and the task is NOT listed for the caller.
        rows = self.wait_rows(waiting_on_actor=LANE_B)
        self.assertEqual([], self.on_me(rows, COORD))
        self.assertEqual(1, len(self.on_me(rows, LANE_B)))

    def test_Q11_field_present_is_listed_for_the_caller_and_carried_on_the_record(self):
        rows = self.wait_rows(waiting_on_actor=COORD)
        listed = self.on_me(rows, COORD)
        self.assertEqual(1, len(listed))
        self.assertEqual(COORD, listed[0]['waiting_on_actor'])

    def test_Q13_switch_off_role_word_is_owed_to_every_current_coordinator(self):
        # No field (switch OFF): is_addressee as it is today, no single-coordinator rule (Q13).
        rows = self.wait_rows()
        self.assertEqual(1, len(self.on_me(rows, COORD)))

    def test_switch_off_record_carries_no_waiting_on_actor_key(self):
        # Condition C2 and the Q11 default: the wait record and the --on-me body are unchanged when the
        # field is absent. The key appears only when the lane carries it.
        rows = self.wait_rows()
        self.assertEqual(CALLER_KEYS, CALLER_KEYS & set(self.on_me(rows, COORD)[0]))
        self.assertNotIn('waiting_on_actor', self.on_me(rows, COORD)[0])
        listed = self.on_me(self.wait_rows(waiting_on_actor=COORD), COORD)[0]
        self.assertEqual(COORD, listed['waiting_on_actor'])


class OwedHttp(TeamHarness):
    """The route, on the in-process backend (C3: the in-lock re-check on both halves)."""

    def setUp(self):
        super().setUp()
        self.clock = [time.time()]
        self.service._now = lambda: self.clock[0]
        self.backend.review_workflow_writes = True
        self.deploy = Path(tempfile.mkdtemp(prefix='owed-664-'))
        self.addCleanup(shutil.rmtree, self.deploy, ignore_errors=True)
        # The one operator is the owner, so the board and the writer see one coordinator candidate (A's rule).
        (self.deploy / 'deployment.private.json').write_text(
            '{"operators": ["%s"]}' % self.ids['olive'], encoding='utf-8')
        self.backend.waiting_on_actor_root = self.deploy
        self.claim(self.carl)

    def wait(self, waiting_on, state='waiting-on-coordinator', expect_by=None, task=None, hours_ago=1,
             waiting_on_actor=None):
        """Plant an open wait held by carl (the claimant), as test_web_waiting._plant_wait does.

        The in-process backend keeps HTTP checkpoints in state['checkpoints'], which the waiting reader does
        not read; a wait is a lane-state comment on the task, so the fixture writes one. ``waiting_on_actor``
        is the value A's writer would store; A's own tests cover the writer's resolution.
        """
        task = task or self.task
        started = datetime.fromtimestamp(self.clock[0], tz=timezone.utc) - timedelta(hours=hours_ago)
        cp_id = 'cp-' + task + '-' + str(hours_ago)
        cp_payload = {'schema_version': 1, 'task': task, 'intent': 'work', 'summary': 'waiting',
                      'next_action': 'wait', 'acceptance': 'done', 'open_items': [], 'previous': None}
        lane = dict(schema_version=1, task=task, checkpoint=cp_id, state=state, waiting_on=waiting_on)
        if expect_by is not None:
            lane['expect_by'] = expect_by
        if waiting_on_actor is not None:
            lane['waiting_on_actor'] = waiting_on_actor
        comments = self.backend.state['tasks'][task].setdefault('comments', [])
        comments.append({'id': cp_id, 'issue_id': task, 'author': self.ids['carl'], 'created_at': iso(started),
                         'text': 'Kind: task-checkpoint-v1\n' + canonical_bytes(cp_payload).decode()})
        comments.append({'id': 'ls-%s-%s' % (task, hours_ago), 'issue_id': task, 'author': self.ids['carl'],
                         'created_at': iso(started + timedelta(seconds=1)),
                         'text': lane_state.PREFIX + canonical_bytes(lane).decode()})
        return lane

    def owed(self, token, query=''):
        return self.request('GET', '/v1/me/owed' + query, token=token)

    def rows_for(self, answer, task=None):
        self.assertEqual(200, answer.status, answer.data)
        return [row for row in answer.data['items'] if row['task'] == (task or self.task)]

    def test_T1a_switch_on_coordinator_wait_is_owed_to_the_resolved_coordinator_only(self):
        lane = self.wait('coordinator', waiting_on_actor=self.ids['olive'])
        self.assertEqual(self.ids['olive'], lane.get('waiting_on_actor'))
        listed = self.rows_for(self.owed(self.olive))
        self.assertEqual(['waiting_on_actor'], [row['owed_by'] for row in listed])
        self.assertEqual([], self.rows_for(self.owed(self.carl)))   # Q1: the lane names olive, not carl

    def test_T1b_wait_on_an_actor_id_is_owed_to_that_actor(self):
        self.wait(self.ids['vera'])
        self.assertEqual(['wait'], [row['owed_by'] for row in self.rows_for(self.owed(self.vera))])
        self.assertEqual([], self.rows_for(self.owed(self.otto)))

    def test_T1c_named_move_to_the_assignee_is_owed_without_a_due(self):
        contribution = self.contribute(self.carl)
        self.assertEqual(201, contribution.status, contribution.data)
        asked = self.review(self.olive, 'request-changes', contribution=contribution.data['contribution']['id'],
                            items=[{'id': 'fix', 'text': 'Fix.'}], next_actor_id=self.ids['carl'])
        self.assertEqual(201, asked.status, asked.data)
        listed = self.rows_for(self.owed(self.carl))
        self.assertEqual(['named_move'], [row['owed_by'] for row in listed])

    def test_T1d_switch_off_coordinator_wait_is_owed_to_the_current_coordinator(self):
        # Q13: no field, role word coordinator, owner olive is the coordinator: listed for olive.
        self.wait('coordinator')
        self.assertEqual(['wait'], [row['owed_by'] for row in self.rows_for(self.owed(self.olive))])
        self.assertEqual([], self.rows_for(self.owed(self.vera)))

    def test_T1e_a_lane_naming_another_actor_beats_a_named_move_to_the_caller(self):
        # Q1: the named move names carl, but the open lane state names vera, so the task is NOT owed to carl.
        contribution = self.contribute(self.carl)
        self.assertEqual(201, contribution.status, contribution.data)
        asked = self.review(self.olive, 'request-changes', contribution=contribution.data['contribution']['id'],
                            items=[{'id': 'fix', 'text': 'Fix.'}], next_actor_id=self.ids['carl'])
        self.assertEqual(201, asked.status, asked.data)
        self.wait(self.ids['vera'])
        self.assertEqual([], self.rows_for(self.owed(self.carl)))

    def test_T10_a_task_owed_but_not_overdue_is_listed(self):
        # The named-move half, with a future due_at and no reason to fire: deadline_snapshot emits nothing,
        # so a build on it drops this task (C3 / T10 kills it).
        contribution = self.contribute(self.carl)
        self.assertEqual(201, contribution.status, contribution.data)
        due = iso(datetime.fromtimestamp(self.clock[0] + 3600, timezone.utc))
        asked = self.review(self.olive, 'request-changes', contribution=contribution.data['contribution']['id'],
                            items=[{'id': 'fix', 'text': 'Fix.'}], next_actor_id=self.ids['carl'], due_at=due)
        self.assertEqual(201, asked.status, asked.data)
        listed = self.rows_for(self.owed(self.carl))
        self.assertEqual(['named_move'], [row['owed_by'] for row in listed])
        self.assertFalse(listed[0]['overdue'])

    def test_T10_a_wait_not_yet_past_expect_by_is_listed(self):
        future = iso(datetime.fromtimestamp(self.clock[0] + 3600, timezone.utc))
        self.wait('coordinator', expect_by=future)
        listed = self.rows_for(self.owed(self.olive))
        self.assertEqual(['wait'], [row['owed_by'] for row in listed])
        self.assertFalse(listed[0]['overdue'])

    def test_T12_a_task_with_an_open_wait_is_listed_once(self):
        self.wait('coordinator')
        self.assertEqual(1, len(self.rows_for(self.owed(self.olive))))

    def test_T2_oldest_first_by_the_wait_start(self):
        second = self.create_task(self.olive, self.project, 'Second owed').data['id']
        self.assertEqual(200, self.request('POST', self.path('/tasks/%s/claim' % second), {},
                                           token=self.carl).status)
        self.wait('coordinator', task=second, hours_ago=1)      # planted first, but started later
        self.wait('coordinator', task=self.task, hours_ago=3)   # started earliest
        answer = self.owed(self.olive)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.task, second], [row['task'] for row in answer.data['items']])

    def test_T2b_oldest_first_mixes_the_named_and_the_wait_halves(self):
        # The named move (carl's contribution, then olive's request-changes) is older than carl's wait. The
        # wait half alone would list the wait first, so only the route's sort puts the named move first.
        second = self.create_task(self.olive, self.project, 'Second owed').data['id']
        self.assertEqual(200, self.request('POST', self.path('/tasks/%s/claim' % second), {},
                                           token=self.carl).status)
        contribution = self.contribute(self.carl)
        self.assertEqual(201, contribution.status, contribution.data)
        asked = self.review(self.olive, 'request-changes', contribution=contribution.data['contribution']['id'],
                            items=[{'id': 'fix', 'text': 'Fix.'}], next_actor_id=self.ids['carl'])
        self.assertEqual(201, asked.status, asked.data)
        self.clock[0] += 7200
        self.wait(self.ids['carl'], task=second, hours_ago=1)
        answer = self.owed(self.carl)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.task, second], [row['task'] for row in answer.data['items']])
        self.assertEqual(['named_move', 'wait'], [row['owed_by'] for row in answer.data['items']])

    def test_T3_demotion_during_the_wait_read_drops_that_project_on_the_in_lock_recheck(self):
        # Caller vera reads Alpha and Beta. Beta's waiting read demotes vera (no membership) before it returns.
        beta = self.create_project(self.olive, 'Beta')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (beta, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        beta_task = self.create_task(self.olive, beta, 'Beta owed').data['id']
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (beta, self.ids['carl']),
                                           {'role': 'contributor'}, token=self.olive).status)
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (beta, beta_task), {},
                                           token=self.carl).status)
        self.wait(self.ids['vera'])
        self.wait(self.ids['vera'], task=beta_task)
        real = self.backend.waiting_read

        def demoting(project_id, principal, args, actor, scope):
            if project_id == beta:
                self.service.state['memberships'][beta].pop(self.ids['vera'], None)
            return real(project_id, principal, args, actor, scope)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=demoting):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual({self.task}, {row['task'] for row in answer.data['items']})
        self.assertNotIn(beta, {row.get('project') for row in answer.data.get('unavailable', [])})

    def test_T3_demotion_during_the_named_read_drops_that_project_on_the_in_lock_recheck(self):
        # Vera is a contributor in Gamma and the assignee of its task; olive's request-changes names her, so the
        # named half lists it. The demotion happens inside owed_snapshot, so only the in-lock re-check can drop it.
        gamma = self.create_project(self.olive, 'Gamma')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (gamma, self.ids['vera']),
                                           {'role': 'contributor'}, token=self.olive).status)
        gamma_task = self.create_task(self.olive, gamma, 'Vera owes').data['id']
        base = '/v1/projects/%s/tasks/%s' % (gamma, gamma_task)
        self.assertEqual(200, self.request('POST', base + '/claim', {}, token=self.vera).status)
        sent = self.request('POST', base + '/reviews', {'operation': 'contribute', 'commit': 'c' * 40,
                                                       'base_commit': 'b' * 40, 'bundle_sha256': 'd' * 64,
                                                       'summary': 'delivered'}, token=self.vera)
        self.assertEqual(201, sent.status, sent.data)
        cid = sent.data['contribution']['id']
        asked = self.request('POST', base + '/reviews', {'operation': 'request-changes', 'contribution': cid,
                                                        'items': [{'id': 'fix', 'text': 'Fix.'}],
                                                        'next_actor_id': self.ids['vera']}, token=self.olive)
        self.assertEqual(201, asked.status, asked.data)
        self.assertIn(gamma_task, {row['task'] for row in self.owed(self.vera).data['items']})   # fixture sanity
        real = self.backend.owed_snapshot

        def demoting(project_id, now, principal, actor):
            found = real(project_id, now, principal, actor)
            if project_id == gamma:
                self.service.state['memberships'][gamma].pop(self.ids['vera'], None)
            return found

        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=demoting):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertNotIn(gamma_task, {row['task'] for row in answer.data['items']})

    def test_T4_unreadable_project_is_named_and_the_rest_are_listed(self):
        beta = self.create_project(self.olive, 'Delta')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (beta, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        self.wait(self.ids['vera'])
        real = self.backend.waiting_read

        def broken(project_id, principal, args, actor, scope):
            if project_id == beta:
                raise HttpError(503, 'unavailable', 'The waiting read is unavailable')
            return real(project_id, principal, args, actor, scope)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=broken):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual({self.task}, {row['task'] for row in answer.data['items']})
        self.assertIn({'project': beta, 'reason': 'unavailable'}, answer.data['unavailable'])
        self.assertFalse(answer.data['complete'])

    def test_T5_switch_off_waiting_on_me_body_is_unchanged_and_the_route_lists_by_role(self):
        self.wait('coordinator')
        answer = self.request('GET', self.path('/waiting?filter=on-me'), token=self.olive)
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(answer.data['items'])
        for item in answer.data['items']:
            self.assertNotIn('waiting_on_actor', item)
        self.assertEqual(['wait'], [row['owed_by'] for row in self.rows_for(self.owed(self.olive))])

    def test_T6_the_route_takes_only_limit_cursor_and_the_caller_actor(self):
        self.assertEqual(422, self.owed(self.olive, '?foo=1').status)
        self.assertEqual(422, self.owed(self.olive, '?limit=101').status)
        self.assertEqual(200, self.owed(self.olive, '?limit=100').status)

    def test_T7_the_project_bound_reports_truncated(self):
        self.wait(self.ids['vera'])
        second = self.create_project(self.olive, 'Epsilon')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (second, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        with mock.patch.object(http_service, 'ME_WORK_MAX_PROJECTS', 1):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(answer.data['truncated'])

    def test_T9_another_actor_is_refused_with_403(self):
        self.assertEqual(403, self.owed(self.olive, '?actor=%s' % self.ids['vera']).status)

    def test_T8_no_token_is_refused(self):
        self.assertEqual(401, self.request('GET', '/v1/me/owed').status)

    def olive_actor(self):
        return self.ids['olive']


class OwedCredentialRefusal(AgentHarness):
    """T8 (plan 4.1): the route is session-only; an agent credential is refused with 403."""

    def test_T8_an_agent_credential_is_refused_session_only(self):
        owner = self.admin_token()
        alex = self.create_account(owner, 'alex', 'alex-password-1')
        token = self.login('alex', 'alex-password-1')[0]
        _, secret, _ = self.agent_secret(token)
        self.assertEqual(403, self.request('GET', '/v1/me/owed', token=secret).status)


class OwedRouteSurface(unittest.TestCase):
    """Route and CLI surface (plan 4.1, 4.2): the pieces exist and the route is session-only."""

    def test_the_route_is_registered_beside_me_work(self):
        self.assertIn('/v1/me/owed', (ROOT / 'http_service.py').read_text(encoding='utf-8'))

    def test_the_cli_action_is_on_the_http_client(self):
        # The HTTP-only route is carried by http_client.py (as owner-todo is); client.py's endpoint transport
        # cannot carry GET /v1/me/owed.
        self.assertIn("'owed'", (ROOT / 'http_client.py').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
