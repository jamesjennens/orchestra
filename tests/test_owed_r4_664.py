"""kittrial-5bb.664 (B) r4: owed-only wait facts, the reverted --on-me filter, honest paging and staging.

Pins every item of the verified r4 plan (REPORT-664-r4-plan.md, table (e)) and its conditions:
- e.1 / e.2  ``waiting --on-me`` is 91cd9e0e's filter whenever no record carries ``waiting_on_actor``
             (MUST-1, R3-5); the Q11 (i) field path is unchanged from ba0052ed (regression pin).
- e.3        a bare actor-id lane is honoured by owed only: the lane actor gets the task with its earliest
             addressed episode as ``since`` (Q1, Q5), everyone else gets nothing.
- e.4 / e.5  R3-2 / R3-3: identical since / due / overdue on InProcessBackend and EndpointBackend.
- e.6        R3-5: the earliest start and the earliest due of all the waits addressed to the recipient.
- e.7        R3-6: a dated wait behind 100 unknown-start waits is reachable (pages, honest beyond the cap).
- e.8        R3-1: a malformed field stages one project's failure; the siblings are still answered.
- e.10       GLM NOTE-5: the store lock is held through the re-check and the publication (regression pin).
- e.11       the store's wait facts are shown to the owed route only.
- e.12       ADDENDUM 664r3-ci-test-isolation: the F3 helper's cleanups stop the ``subprocess.run`` patch.

Fail-first: every test fails on ba0052ed by assertion, except the two regression pins e.2 and e.10
(QUESTION 10); their evidence is the mutant kill (M2, M10). Where a plan item has an endpoint half, it is
its own POSIX-only method so the in-process half still runs where fcntl is unavailable. Fixtures only.
"""
import json
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_service
import waits
import work
import test_owed_r3_664 as r3
from test_http_web import TeamHarness
from test_owed_r2_664 import append_wait, iso, make_open_task
from test_owed_r3_664 import POSIX, append_approval, append_contribution, append_review_request

# r3._EndpointWriteHarness and r3.F3RealHttpWritersParityTests are reached through the module: an imported
# TestCase class is collected again by the loader, which would run F3's two tests a second time here.

NOW = datetime(2026, 12, 15, 14, 3, 1, tzinfo=timezone.utc)
H = timedelta(hours=1)
ACTORS = ['coord-a', 'coord-b', 'rev-a', 'rev-b', 'worker-a']


# ------------------------------------------------------------------ fixtures (the plan's P1 / P1f / P4 / P5 / R3-5)
def _registry():
    return {'schema_version': 1, 'records': {}, 'owners': {}}


def _fresh(row):
    return json.loads(json.dumps(row))


def _p1():
    """GLM P1 (switch OFF): a delivery, its approval by coord-a, a bare actor-id checkpoint naming coord-b."""
    row = make_open_task('p1', 'worker-a', NOW - 5 * H)
    cid = append_contribution(row, 'worker-a', NOW - 4 * H)
    append_approval(row, 'coord-a', cid, NOW - 3 * H)
    append_wait(row, 'worker-a', 'coord-b', NOW - 2 * H)
    return row


def _p1f():
    """GLM P1f (switch ON): P1's lane wait carries waiting_on_actor='coord-b' (the Q11 (i) shape)."""
    row = make_open_task('p1f', 'worker-a', NOW - 5 * H)
    cid = append_contribution(row, 'worker-a', NOW - 4 * H)
    append_approval(row, 'coord-a', cid, NOW - 3 * H)
    append_wait(row, 'worker-a', 'coordinator', NOW - 2 * H, waiting_on_actor='coord-b')
    return row


def _p4():
    """GLM P4: a delivery, a review request to rev-b, a bare actor-id checkpoint naming rev-a."""
    row = make_open_task('p4', 'worker-a', NOW - 5 * H)
    cid = append_contribution(row, 'worker-a', NOW - 4 * H)
    append_review_request(row, 'coord-a', cid, 'rev-b', NOW - 3 * H)
    append_wait(row, 'worker-a', 'rev-a', NOW - 2 * H, state='waiting-on-review')
    return row


def _p5():
    """GLM P5: one bare actor-id wait naming coord-b."""
    row = make_open_task('p5', 'worker-a', NOW - 5 * H)
    append_wait(row, 'worker-a', 'coord-b', NOW - 2 * H)
    return row


def _r35(worker='worker-a', requester='coord-a', reviewer='rev-x'):
    """Codex R3-5: three waits addressed to one reviewer on one task (delivery 09:03:01Z, invitation
    09:08:01Z, direct checkpoint 11:03:01Z naming the reviewer; no expect_by)."""
    row = make_open_task('t-r35', worker, NOW - 6 * H)
    cid = append_contribution(row, worker, NOW - 5 * H)
    append_review_request(row, requester, cid, reviewer, NOW - 4 * H - timedelta(minutes=55))
    append_wait(row, worker, reviewer, NOW - 3 * H, state='waiting-on-review')
    return row


def _on_me(row, actor, scope='all'):
    return waits.read([_fresh(row)], actor, _registry(), ['--on-me', '--json'], operators=ACTORS,
                      project='alpha', now=NOW, scope=scope)


def _brief(read, field=None):
    rows = [(w['task'], w['episode_id'], w['source'], w.get('waiting_on'), w.get('started_at'))
            for w in read['items']]
    if field is not None:
        rows = [row + (w.get(field),) for row, w in zip(rows, read['items'])]
    return rows


def _owed(row, actor, operators=ACTORS):
    return work.owed([_fresh(row)], actor, _registry(), ['--json'], operators=list(operators),
                     project='alpha', now=NOW)


def _rows(out):
    return [(i['task'], i['owed_by'], i['since'], i['due_at'], i['overdue']) for i in out['items']]


# 91cd9e0e's `waiting --on-me` rows for the fixtures, read at NOW for every listed operator: (task, episode_id,
# source, waiting_on, started_at). scope='own' reads the same rows. Episode ids are sha256-based and deterministic.
DELIVERY_P1 = ('p1', '05129878e8d17968ad5fc3afa4d7ece4', 'delivery-awaiting-integration', 'coordinator',
               '2026-12-15T11:03:01Z')
LANE_P1 = ('p1', 'ed4ce04696f38c7e5b1c9e0d658242c1', 'lane-state-v1', 'coord-b', '2026-12-15T12:03:01Z')
DELIVERY_P4 = ('p4', 'e2182753d9750ab9bdb1674feb197ccd', 'delivery-awaiting-review', 'reviewer',
               '2026-12-15T10:03:01Z')
REQUEST_P4 = ('p4', '23d2df3a81f12a96bac6024b77961e74', 'review-request', 'rev-b', '2026-12-15T11:03:01Z')
LANE_P4 = ('p4', 'b4272814f968e42ec503366bdcc31f48', 'lane-state-v1', 'rev-a', '2026-12-15T12:03:01Z')
LANE_P5 = ('p5', '90fbdf260852b6c805490a135250769e', 'lane-state-v1', 'coord-b', '2026-12-15T12:03:01Z')
BASE_ON_ME = {
    'P1': {'coord-a': [DELIVERY_P1], 'coord-b': [DELIVERY_P1, LANE_P1], 'rev-a': [DELIVERY_P1],
           'rev-b': [DELIVERY_P1], 'worker-a': [DELIVERY_P1]},
    'P4': {'coord-a': [], 'coord-b': [], 'rev-a': [LANE_P4], 'rev-b': [DELIVERY_P4, REQUEST_P4],
           'worker-a': []},
    'P5': {'coord-a': [], 'coord-b': [LANE_P5], 'rev-a': [], 'rev-b': [], 'worker-a': []},
}
# ba0052ed's rows for P1f: the field names coord-b across the task's episodes, so coord-b alone sees the
# delivery (it carries the field) and nobody else sees anything.
FIELD_DELIVERY_P1F = ('p1f', 'b0ad3c8407350b3f39441b04d0228dc7', 'delivery-awaiting-integration',
                      'coordinator', '2026-12-15T11:03:01Z', 'coord-b')


class R4OnMeFilterTests(unittest.TestCase):
    """e.1 / e.2: the --on-me filter (MUST-1, R3-5 and the Q11 (i) field path)."""

    def test_R4_P1_P4_P5_on_me_identical_to_base(self):
        # With no waiting_on_actor on any record the filter is 91cd9e0e's: the bare actor-id checkpoint
        # hides nothing, so the approver (P1) and the invited reviewer (P4) keep their episodes.
        for name, fixture in (('P1', _p1), ('P4', _p4), ('P5', _p5)):
            for actor in ACTORS:
                for scope in ('all', 'own'):
                    with self.subTest(fixture=name, actor=actor, scope=scope):
                        self.assertEqual(BASE_ON_ME[name][actor], _brief(_on_me(fixture(), actor, scope)))

    def test_R4_field_path_identical_to_ba0052ed(self):
        # Regression pin (QUESTION 10): the switch-ON shape keeps r3's Q11 (i) rule.
        for actor in ACTORS:
            for scope in ('all', 'own'):
                with self.subTest(actor=actor, scope=scope):
                    expected = [FIELD_DELIVERY_P1F] if actor == 'coord-b' else []
                    self.assertEqual(expected, _brief(_on_me(_p1f(), actor, scope), field='waiting_on_actor'))


# ------------------------------------------------------------------ both backends (real HTTP writers)
def _both_backends(case):
    """The in-process and the endpoint harness, each cleaned up through the test's own cleanups ((h) form)."""
    inproc = TeamHarness('runTest')
    inproc.setUp()
    case.addCleanup(inproc.doCleanups)
    inproc.backend.review_workflow_writes = True
    ep = r3._EndpointWriteHarness('runTest')
    ep.setUp()
    case.addCleanup(ep.doCleanups)
    return inproc, ep


def _lane(task):
    return {'schema_version': 1, 'task': task, 'state': 'waiting-on-coordinator', 'waiting_on': 'coordinator'}


def _owed_both(case, inproc, ep, when):
    """Read /v1/me/owed on both backends at ``when``: {backend: sorted (owed_by, since, due_at, overdue)}."""
    inproc.clock[0] = when.timestamp()
    ep.clock[0] = when.timestamp()
    rows = {}
    for name, harness in (('in-process', inproc), ('endpoint', ep)):
        answer = harness.request('GET', '/v1/me/owed', token=harness.olive)
        case.assertEqual(200, answer.status, answer.data)
        rows[name] = sorted((i['owed_by'], i['since'], i['due_at'], i['overdue']) for i in answer.data['items'])
    return rows


@POSIX
class R4BothBackendsTests(unittest.TestCase):
    """e.4 / e.5: R3-2 and R3-3, real writers on InProcessBackend and EndpointBackend."""

    def test_R4_R3_2_second_checkpoint_same_since_due_overdue_both_backends(self):
        inproc, ep = _both_backends(self)
        # In-process: a waiting checkpoint at 11:03:01Z, a second one at 13:03:01Z chained with `previous`.
        inproc.clock = [(NOW - 3 * H).timestamp()]
        inproc.service._now = lambda: inproc.clock[0]
        inproc.claim(inproc.carl)
        c1 = inproc.request('POST', inproc.path('/tasks/%s/checkpoints' % inproc.task),
                            {'summary': 'Waiting on coordinator', 'lane_state': _lane(inproc.task)},
                            token=inproc.carl)
        self.assertEqual(201, c1.status, c1.data)
        inproc.clock[0] = (NOW - H).timestamp()
        c2 = inproc.request('POST', inproc.path('/tasks/%s/checkpoints' % inproc.task),
                            {'summary': 'Still waiting', 'previous': c1.data['checkpoint']['id'],
                             'lane_state': _lane(inproc.task)}, token=inproc.carl)
        self.assertEqual(201, c2.status, c2.data)
        # Endpoint: the same two writes through the canonical backend.
        task = 'alpha-r32'
        path = '/v1/projects/alpha/tasks/%s' % task
        ep.clock[0] = (NOW - 3 * H).timestamp()
        ep.ep_rows['alpha'] = [make_open_task(task, ep.ids['carl'], NOW - 6 * H)]
        brief = ep.request('GET', path + '/brief', token=ep.carl)
        e1 = ep.request('POST', path + '/checkpoints',
                        {'previous': None, 'activity_cursor': brief.data['activity_cursor'], 'intent': 'work',
                         'acceptance': 'done', 'next_action': 'wait', 'summary': 'Waiting on coordinator',
                         'lane_state': _lane(task)}, token=ep.carl)
        self.assertEqual(201, e1.status, e1.data)
        ep.clock[0] = (NOW - H).timestamp()
        brief = ep.request('GET', path + '/brief', token=ep.carl)
        e2 = ep.request('POST', path + '/checkpoints',
                        {'previous': e1.data['comment_id'], 'activity_cursor': brief.data['activity_cursor'],
                         'intent': 'work', 'acceptance': 'done', 'next_action': 'wait',
                         'summary': 'Still waiting', 'lane_state': _lane(task)}, token=ep.carl)
        self.assertEqual(201, e2.status, e2.data)
        # The second checkpoint does not restart the wait: since is the first checkpoint, due 4h later.
        self.assertEqual({'in-process': [('wait', iso(NOW - 3 * H), iso(NOW + H), False)],
                          'endpoint': [('wait', iso(NOW - 3 * H), iso(NOW + H), False)]},
                         _owed_both(self, inproc, ep, NOW))
        self.assertEqual({'in-process': [('wait', iso(NOW - 3 * H), iso(NOW + H), True)],
                          'endpoint': [('wait', iso(NOW - 3 * H), iso(NOW + H), True)]},
                         _owed_both(self, inproc, ep, NOW + 5 * H))

    def test_R4_R3_3_respond_anchors_delivery_both_backends(self):
        inproc, ep = _both_backends(self)
        # In-process: contribute 10:03:01Z, request-changes 11:03:01Z, respond 12:03:01Z.
        inproc.clock = [(NOW - 4 * H).timestamp()]
        inproc.service._now = lambda: inproc.clock[0]
        inproc.claim(inproc.carl)
        delivery = inproc.contribute(inproc.carl)
        self.assertEqual(201, delivery.status, delivery.data)
        brief = inproc.request('GET', inproc.path('/tasks/%s/brief' % inproc.task), token=inproc.carl).data
        inproc.clock[0] = (NOW - 3 * H).timestamp()
        changes = inproc.review(inproc.olive, 'request-changes',
                                contribution=brief['review']['contribution']['id'],
                                previous=brief['review']['latest_id'],
                                items=[{'id': 'item-1', 'text': 'Handle an empty page'}])
        self.assertEqual(201, changes.status, changes.data)
        brief = inproc.request('GET', inproc.path('/tasks/%s/brief' % inproc.task), token=inproc.carl).data
        inproc.clock[0] = (NOW - 2 * H).timestamp()
        response = inproc.review(inproc.carl, 'respond', contribution=brief['review']['contribution']['id'],
                                 previous=brief['review']['latest_id'],
                                 resolutions=[{'request': q['request'], 'item': q['id'], 'reason': 'Done',
                                               'evidence': 'revision 2'} for q in brief['review']['requests']])
        self.assertEqual(201, response.status, response.data)
        # Endpoint: the same three writes through the canonical backend.
        task = 'alpha-r33'
        path = '/v1/projects/alpha/tasks/%s' % task
        ep.clock[0] = (NOW - 4 * H).timestamp()
        ep.ep_rows['alpha'] = [make_open_task(task, ep.ids['carl'], NOW - 6 * H)]
        delivery = ep.request('POST', path + '/reviews',
                              {'operation': 'contribute', 'operation_id': 'op-r33-c1', 'previous': None,
                               'repository': 'ssh://git/example', 'commit': 'c' * 40, 'base_commit': 'b' * 40,
                               'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'd' * 64},
                               'summary': 'Delivered', 'supersedes': None}, token=ep.carl)
        self.assertEqual(201, delivery.status, delivery.data)
        brief = ep.request('GET', path + '/brief', token=ep.carl).data
        ep.clock[0] = (NOW - 3 * H).timestamp()
        changes = ep.request('POST', path + '/reviews',
                             {'operation': 'request-changes', 'schema_version': 1, 'operation_id': 'op-r33-a1',
                              'contribution': brief['review']['contribution']['id'],
                              'previous': brief['review']['latest_id'],
                              'items': [{'id': 'item-1', 'text': 'Handle an empty page'}]}, token=ep.olive)
        self.assertEqual(201, changes.status, changes.data)
        brief = ep.request('GET', path + '/brief', token=ep.carl).data
        ep.clock[0] = (NOW - 2 * H).timestamp()
        response = ep.request('POST', path + '/reviews',
                              {'operation': 'respond', 'schema_version': 1, 'operation_id': 'op-r33-s1',
                               'contribution': brief['review']['contribution']['id'],
                               'previous': brief['review']['latest_id'],
                               'resolutions': [{'request': q['request'], 'item': q['id'], 'reason': 'Done',
                                                'evidence': 'revision 2'} for q in brief['review']['requests']]},
                              token=ep.carl)
        self.assertEqual(201, response.status, response.data)
        # The delivery wait is anchored on the respond: since 12:03:01Z, due 16:03:01Z, not overdue at NOW.
        self.assertEqual({'in-process': [('wait', iso(NOW - 2 * H), iso(NOW + 2 * H), False)],
                          'endpoint': [('wait', iso(NOW - 2 * H), iso(NOW + 2 * H), False)]},
                         _owed_both(self, inproc, ep, NOW))
        self.assertEqual({'in-process': [('wait', iso(NOW - 2 * H), iso(NOW + 2 * H), True)],
                          'endpoint': [('wait', iso(NOW - 2 * H), iso(NOW + 2 * H), True)]},
                         _owed_both(self, inproc, ep, NOW + 5 * H))


# ------------------------------------------------------------------ the owed route, in-process store
class _OwedHarness(TeamHarness):
    """TeamHarness at the fixed clock, with planted rows."""

    def setUp(self):
        super().setUp()
        self.clock = [NOW.timestamp()]
        self.service._now = lambda: self.clock[0]

    def plant(self, project_id, row):
        row['project_id'] = project_id
        self.backend.state['tasks'][row['id']] = row

    def owed(self, token):
        answer = self.request('GET', '/v1/me/owed', token=token)
        self.assertEqual(200, answer.status, answer.data)
        return answer.data


class R4OwedLaneTests(_OwedHarness):
    """e.3: a bare actor-id lane is honoured by owed only (Q1), with the earliest addressed episode (Q5)."""

    def setUp(self):
        super().setUp()
        self.assertEqual(200, self.request('PUT', self.path('/members/%s' % self.ids['vera']),
                                           {'role': 'coordinator'}, token=self.olive).status)

    def test_R4_direct_actor_id_lane_is_owed_only_earliest_since(self):
        # Canonical transport (client.py owed): coord-a approved the delivery and is not owed the task
        # any more; coord-b, whom the checkpoint names, is owed it since the approval (Q5).
        self.assertEqual([], _owed(_p1(), 'coord-a')['items'])
        coord_b = _owed(_p1(), 'coord-b')
        self.assertEqual([('p1', 'wait', iso(NOW - 3 * H), iso(NOW + H), False)], _rows(coord_b))
        self.assertTrue(coord_b['complete'])
        self.assertFalse(coord_b['truncated'])
        # The same rows planted in the in-process store, through /v1/me/owed: olive is coord-a, vera coord-b.
        row = make_open_task('p1', self.ids['carl'], NOW - 5 * H)
        cid = append_contribution(row, self.ids['carl'], NOW - 4 * H)
        append_approval(row, self.ids['olive'], cid, NOW - 3 * H)
        append_wait(row, self.ids['carl'], self.ids['vera'], NOW - 2 * H)
        self.plant(self.project, row)
        self.assertEqual([], [r['task'] for r in self.owed(self.olive)['items']])
        self.assertEqual([('p1', 'wait', iso(NOW - 3 * H), iso(NOW + H), False)], _rows(self.owed(self.vera)))

    @POSIX
    def test_R4_direct_actor_id_lane_endpoint(self):
        # The endpoint backend runs the canonical owed read; the lane rule is the same there.
        ep = r3._EndpointWriteHarness('runTest')
        ep.setUp()
        self.addCleanup(ep.doCleanups)
        row = make_open_task('p1', ep.ids['carl'], NOW - 5 * H)
        cid = append_contribution(row, ep.ids['carl'], NOW - 4 * H)
        append_approval(row, ep.ids['olive'], cid, NOW - 3 * H)
        append_wait(row, ep.ids['carl'], ep.ids['vera'], NOW - 2 * H)
        ep.ep_rows['alpha'] = [row]
        ep.clock[0] = NOW.timestamp()
        for token, expected in ((ep.olive, []), (ep.vera, [('p1', 'wait', iso(NOW - 3 * H), iso(NOW + H), False)])):
            answer = ep.request('GET', '/v1/me/owed', token=token)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual(expected, _rows(answer.data))


class R4EarliestAddressedTests(_OwedHarness):
    """e.6: R3-5, the earliest start and the earliest due of all the waits addressed to the recipient."""

    def setUp(self):
        super().setUp()
        self.assertEqual(200, self.request('PUT', self.path('/members/%s' % self.ids['vera']),
                                           {'role': 'coordinator'}, token=self.olive).status)

    EXPECTED = [('t-r35', 'wait', '2026-12-15T09:03:01Z', '2026-12-15T13:03:01Z', True)]

    def test_R4_R3_5_earliest_start_and_due_of_all_addressed_waits(self):
        # Delivery 09:03:01Z, invitation 09:08:01Z, direct checkpoint 11:03:01Z: the defaults are 13:03:01Z,
        # 13:08:01Z and 15:03:01Z; the earliest start and the earliest due win, so the row is overdue at NOW.
        self.assertEqual(self.EXPECTED, _rows(_owed(_r35(), 'rev-x', operators=ACTORS + ['rev-x'])))

    def test_R4_R3_5_in_process(self):
        self.plant(self.project, _r35(worker=self.ids['carl'], requester=self.ids['olive'],
                                     reviewer=self.ids['vera']))
        self.assertEqual(self.EXPECTED, _rows(self.owed(self.vera)))

    @POSIX
    def test_R4_R3_5_endpoint(self):
        ep = r3._EndpointWriteHarness('runTest')
        ep.setUp()
        self.addCleanup(ep.doCleanups)
        ep.ep_rows['alpha'] = [_r35(worker=ep.ids['carl'], requester=ep.ids['olive'], reviewer=ep.ids['vera'])]
        ep.clock[0] = NOW.timestamp()
        answer = ep.request('GET', '/v1/me/owed', token=ep.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(self.EXPECTED, _rows(answer.data))


class R4PagingTests(_OwedHarness):
    """e.7: R3-6, a dated wait behind a page of unknown-start waits."""

    def plant_unknown_starts(self, count, prefix, started):
        """``count`` open tasks with one tolerated unknown-start coordinator wait each (as F2/F7 plant them)."""
        for index in range(count):
            row = make_open_task('%s%03d' % (prefix, index), self.ids['carl'], started - H)
            append_wait(row, self.ids['carl'], 'coordinator', started)
            for comment in row['comments']:
                comment['created_at'] = 'not-a-time'
            self.plant(self.project, row)

    def plant_dated(self):
        row = make_open_task('dated', self.ids['carl'], NOW - 17 * 24 * H)
        append_wait(row, self.ids['carl'], 'coordinator', NOW - 16 * 24 * H)
        self.plant(self.project, row)

    def owed_pages(self):
        """Every page of /v1/me/owed for the owner: (first page, tasks over all pages, page count)."""
        first = self.owed(self.olive)
        tasks = [i['task'] for i in first['items']]
        cursor = first.get('next_cursor')
        pages = 1
        while cursor and pages < 10:
            answer = self.request('GET', '/v1/me/owed?cursor=%s' % cursor, token=self.olive)
            self.assertEqual(200, answer.status, answer.data)
            tasks += [i['task'] for i in answer.data['items']]
            cursor = answer.data.get('next_cursor')
            pages += 1
        return first, tasks, pages

    def canonical(self):
        rows = [self.backend.state['tasks'][tid] for tid in sorted(self.backend.state['tasks'])]
        return work.owed(rows, self.ids['olive'], _registry(), ['--json'], operators=[self.ids['olive']],
                         project=self.project, now=NOW)

    def test_R4_R3_6_dated_wait_reachable_behind_100_unknown_starts(self):
        self.plant_unknown_starts(100, 'u', NOW - 20 * 24 * H)
        self.plant_dated()
        first, tasks, pages = self.owed_pages()
        self.assertEqual('dated', tasks[0], tasks[:3])          # age order (Q5): nulls sort last
        self.assertEqual(101, len(tasks))
        self.assertEqual(101, len(set(tasks)))
        self.assertEqual(3, pages)
        self.assertFalse(first['truncated'])
        # complete stays False for the 100 tolerant rows (the F2 advisory), not for a cut.
        self.assertEqual(['unreadable_tasks'], [e['reason'] for e in first['unavailable']])
        self.assertEqual(100, len(first['unavailable'][0]['tasks']))
        # The same rows through the canonical transport (client.py owed): the dated wait is listed first.
        cli = self.canonical()
        self.assertEqual('dated', [i['task'] for i in cli['items']][0])
        self.assertEqual(['unreadable_tasks'], [e['reason'] for e in cli['unavailable']])

    def test_R4_R3_6_beyond_the_page_cap_the_cut_is_honest(self):
        # 4 x 100 unknown-start waits ahead of the dated one: three pages do not reach it, and the read says so.
        for group in range(4):
            self.plant_unknown_starts(100, 'u%d' % group, NOW - (20 + group) * 24 * H)
        self.plant_dated()
        first, tasks, pages = self.owed_pages()
        self.assertEqual(300, len(set(tasks)))
        self.assertEqual(300, len(tasks))
        self.assertEqual(6, pages)
        self.assertNotIn('dated', tasks)
        self.assertTrue(first['truncated'])
        self.assertFalse(first['complete'])
        cli = self.canonical()
        self.assertNotIn('dated', [i['task'] for i in cli['items']])
        self.assertTrue(cli['truncated'])
        self.assertFalse(cli['complete'])


class R4MalformedReadTests(_OwedHarness):
    """e.8: R3-1, a malformed field stages one project's failure and keeps the siblings."""

    def setUp(self):
        super().setUp()
        self.beta = self.create_project(self.olive, 'BetaR31')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (self.beta, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        sibling = make_open_task('beta-w', self.ids['carl'], NOW - 3 * H)
        append_wait(sibling, self.ids['carl'], self.ids['vera'], NOW - 2 * H)
        self.plant(self.beta, sibling)
        self.real_wait = self.backend.waiting_read
        self.pages = []

    def read_with(self, answer_for_alpha, demote=False):
        """GET /v1/me/owed for vera while Alpha's waiting_read (5 positional args) answers ``answer_for_alpha``."""

        def fake(project_id, principal, args, actor, scope):
            if project_id != self.project:
                return self.real_wait(project_id, principal, args, actor, scope)
            self.pages.append(list(args))
            if demote:
                self.service.state['memberships'][self.project].pop(self.ids['vera'], None)
            return answer_for_alpha
        with mock.patch.object(self.backend, 'waiting_read', side_effect=fake):
            return self.request('GET', '/v1/me/owed', token=self.vera)

    def assert_staged(self, answer):
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['beta-w'], [r['task'] for r in answer.data['items']], answer.data)
        self.assertEqual([{'project': self.project, 'reason': 'unexpected_shape'}], answer.data['unavailable'])
        self.assertFalse(answer.data['complete'])
        self.assertEqual([['--on-me', '--limit', '100', '--offset', '0', '--stale-offset', '0']], self.pages)

    def test_R4_R3_1_malformed_field_stages_project_failure_and_keeps_siblings(self):
        # A count the merge cannot compare: one page is read and the project is staged, not raised.
        real_page = self.real_wait(self.project, None, ['--on-me', '--limit', '100', '--offset', '0',
                                                       '--stale-offset', '0'], self.ids['vera'], 'all')
        self.assert_staged(self.read_with(dict(real_page, total='invalid')))
        # A malformed field inside a record: typed before it is consumed (listed as `since: 5` otherwise).
        self.pages.clear()
        self.assert_staged(self.read_with({
            'items': [{'task': 't9', 'episode_id': 'ep-9', 'source': 'lane-state-v1', 'actor': self.ids['carl'],
                       'waiting_on': 'coordinator', 'started_at': 5}],
            'total': 1, 'next_offset': None, 'stale': [], 'stale_count': 0, 'stale_next_offset': None,
            'aged_out_count': 0, 'unreadable': [], 'unreadable_tasks': [],
        }))
        # The same bad read while vera is demoted inside it: Alpha is not readable at the re-check, so
        # it is absent (not staged) and the answer is complete.
        self.pages.clear()
        answer = self.read_with({'items': [], 'total': 'invalid', 'next_offset': None, 'stale': [],
                                 'stale_count': 0, 'stale_next_offset': None, 'aged_out_count': 0,
                                 'unreadable': [], 'unreadable_tasks': []}, demote=True)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['beta-w'], [r['task'] for r in answer.data['items']], answer.data)
        self.assertEqual([], answer.data['unavailable'])
        self.assertTrue(answer.data['complete'])
        self.assertNotIn(self.ids['vera'], self.service.state['memberships'][self.project])


class R4LockHeldTests(_OwedHarness):
    """e.10 (GLM NOTE-5): the store lock is held through the re-check and the publication."""

    def test_R4_lock_held_through_recheck_and_publication(self):
        self.claim(self.carl)
        append_wait(self.backend.state['tasks'][self.task], self.ids['carl'], 'coordinator', NOW - H)
        service = self.service
        real = http_service.ApiHandler._agent_may_read
        seen = {'rechecks': 0, 'landed': [], 'owned': []}
        committed = threading.Event()
        pid = self.project

        def demote():
            with service.store.lock:
                service.state['memberships'][pid].pop(self.ids['olive'], None)
            committed.set()

        def wrapped(handler, principal, project_id, *args, **kwargs):
            answer = real(handler, principal, project_id, *args, **kwargs)
            if project_id == pid:
                seen['rechecks'] += 1
                if seen['rechecks'] == 2:           # the re-check after the reads
                    lock = service.store.lock
                    seen['owned'].append(bool(getattr(lock, '_is_owned', lambda: None)()))
                    threading.Thread(target=demote, daemon=True).start()
                    seen['landed'].append(committed.wait(1.0))
            return answer

        with mock.patch.object(http_service.ApiHandler, '_agent_may_read', wrapped):
            answer = self.request('GET', '/v1/me/owed', token=self.olive)
        self.assertEqual(2, seen['rechecks'])
        self.assertEqual([True], seen['owned'])
        self.assertEqual([False], seen['landed'])
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.task], [i['task'] for i in answer.data['items']])
        self.assertTrue(committed.wait(5.0))
        self.assertNotIn(self.ids['olive'], service.state['memberships'][pid])


class R4OwedOnlyFactsTests(_OwedHarness):
    """e.11: the store's wait facts reach the owed route only."""

    def test_R4_facts_are_shown_to_owed_only(self):
        self.clock[0] = (NOW - H).timestamp()
        self.claim(self.carl)
        checkpoint = self.request('POST', self.path('/tasks/%s/checkpoints' % self.task),
                                  {'summary': 'Waiting on coordinator', 'lane_state': _lane(self.task)},
                                  token=self.carl)
        self.assertEqual(201, checkpoint.status, checkpoint.data)
        self.clock[0] = NOW.timestamp()
        # The owed route sees the HTTP-written record...
        self.assertEqual([(self.task, 'wait', iso(NOW - H), iso(NOW + 3 * H), False)], _rows(self.owed(self.olive)))
        # ...and the public waiting surfaces are 91cd9e0e's: none of them does.
        for suffix in ('/waiting?filter=on-me', '/waiting'):
            answer = self.request('GET', self.path(suffix), token=self.olive)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual([], answer.data['items'], suffix)
            self.assertEqual(0, answer.data['total'], suffix)
        me_work = self.request('GET', '/v1/me/work', token=self.olive)
        self.assertEqual(200, me_work.status, me_work.data)
        self.assertEqual([], me_work.data['waiting_on_you']['items'])
        self.assertEqual(0, me_work.data['waiting_on_you']['total'])
        summary = self.request('GET', self.path(), token=self.olive)
        self.assertEqual(200, summary.status, summary.data)
        self.assertEqual(0, summary.data['overdue_escalations']['total'])


@POSIX
class HR4HelperPatchTests(unittest.TestCase):
    """e.12 (ADDENDUM 664r3-ci-test-isolation): nothing stays patched after the F3 helper's cleanups."""

    def test_H_patch_stopped_when_the_F3_helper_cleanups_run(self):
        original = subprocess.run
        self.assertEqual(0, len(mock._patch._active_patches))
        instance = r3.F3RealHttpWritersParityTests(
            'test_F3_real_http_checkpoint_write_matches_across_both_backends')
        instance._run_inprocess_and_endpoint(lambda inproc, ep, base_dt: None)
        # The endpoint helper's subprocess.run patch is live until the cleanups registered on the F3 instance run.
        self.assertIsNot(subprocess.run, original)
        instance.doCleanups()
        self.assertIs(subprocess.run, original)
        self.assertEqual(0, len(mock._patch._active_patches))


if __name__ == '__main__':
    unittest.main()
