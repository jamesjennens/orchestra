"""kittrial-5bb.207 r2: the r1 review (request 01a265c6, codexrev 1b1dabb3 R1-R12, agyjj a764e491 F1-F6).

Every route item is driven through GET /v1/agents/me/wait (worker form, and the coordinator form where named). The
activity items (R8-R10, F3, F5, R12) are service-level, where their interleavings can be placed exactly.
"""
import contextlib
import http.client
import io
import json
import subprocess
import threading
import time
import unittest
from unittest import mock

import http_auth
import http_service
import test_coordinator_blocking_wait as blocking
import test_wait_activity_handoff_207 as handoff
import test_wait_delivery_conditions_207 as conditions
import waiting
from test_worker_hold_207 import WORKER, WorkerHoldCase


def raw(port, path, token):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        connection.request('GET', path, headers={'Authorization': 'Bearer ' + token})
        response = connection.getresponse()
        body = response.read().decode()
        return response.status, response.getheader('Retry-After'), json.loads(body)
    finally:
        connection.close()


class Case(WorkerHoldCase):
    def credential(self, token=None):
        return self.service.authenticate(token or self.agent).credential_id

    @contextlib.contextmanager
    def occupied(self, token=None):
        """This credential's one wait place is taken (as by another hold of it)."""
        key = self.credential(token)
        self.assertTrue(self.slots.take(key, 20, 1, 'elsewhere', None))
        try:
            yield
        finally:
            self.slots.release(key)

    @contextlib.contextmanager
    def churn(self):
        """The authority scope changes between the route's answer and its final validation (a membership or note
        change elsewhere that leaves the caller authorized)."""
        real = http_service.ApiHandler._finalize_wait

        def changed(handler, ctx, status, response):
            handler._wait_scope_at_read = ('changed',)
            return real(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', changed):
            yield

    def unentitle(self, agent_id=None):
        answer = self.request('PATCH', '/v1/agents/%s' % (agent_id or self.agent_id), {'projects': []},
                              token=self.tokens['cora'])
        self.assertEqual(200, answer.status, answer.data)


class R1FinalValidationKeepsTheContract(Case):
    """R1 / F2: a final rebuild never turns a refusal into a projection, nor a held read into a plain poll."""

    def test_a_worker_busy_refusal_stays_busy(self):
        since = self.worker_since()
        with self.occupied(), self.churn():
            status, retry, body = raw(self.port, WORKER + '?timeout=3&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)
        self.assertNotIn('fingerprint', body)

    def test_an_incomplete_held_read_stays_unavailable(self):
        since = self.worker_since()
        incomplete = mock.patch.object(http_service.ApiHandler, '_agent_project_tasks',
                                       lambda handler, project_id, many=False: {'tasks': [], 'complete': False,
                                                                                'queue': {}})
        with incomplete, self.churn():
            status, retry, body = raw(self.port, WORKER + '?timeout=3&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)

    def test_a_coordinator_busy_answer_stays_busy(self):
        since = self.baseline()['fingerprint']
        with self.occupied(), self.churn():
            status, retry, body = raw(self.port, blocking.WAIT + '&comments=others&timeout=3&since=' + since,
                                      self.agent)
        self.assertEqual((200, '5'), (status, retry), body)
        self.assertEqual({'blocked': False, 'reason': 'busy'}, body.get('wait'))
        self.assertNotIn('items', body)

    def test_an_invalid_timeout_stays_refused(self):
        since = self.worker_since()
        with self.churn():
            status, _retry, body = raw(self.port, WORKER + '?timeout=26&since=' + since, self.agent)
        self.assertEqual(400, status, body)

    def test_a_held_answer_rebuilt_keeps_its_hold_contract(self):
        since = self.worker_since()
        with self.churn():
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual('soft', answer.data.get('wait', {}).get('deadline_kind'), answer.data)


class R2NoEligibleProjectNoHold(Case):
    """R2 / F4: with no eligible project there is nothing to hold for: the ordinary empty 200, no slot, no sleep."""

    def test_an_unentitled_worker_takes_no_slot_and_never_sleeps(self):
        self.unentitle()
        since = self.worker_since()
        entered, release, seen = self.sleep_gate()
        release.set()
        taken = []
        real_take = self.slots.take

        def take(*args, **kwargs):
            taken.append(args[0])
            return real_take(*args, **kwargs)
        with mock.patch.object(self.slots, 'take', take):
            answer = self.worker('timeout=5&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(([], []), (taken, seen))
        self.assertNotIn('wait', answer.data)

    def test_losing_the_last_project_ends_the_hold_at_the_next_pass(self):
        since = self.worker_since()
        entered, release, seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.worker('timeout=5&since=' + since))
        try:
            self.assertTrue(entered.wait(20))
            self.unentitle()
        finally:
            release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(200, box['answer'].status, box['answer'].data)
        self.assertEqual(1, len(seen), 'the hold slept again after its last eligible project was gone')
        self.assertTrue(self.free())


class R3QuietScanFloor(Case):
    """R3: successive scans start at least WAIT_INTERVAL apart; a deadline that leaves no room ends without a scan."""

    def schedule(self, interval, timeout, cost=0.1):
        clock = blocking.ServerClock()
        real_monotonic = time.monotonic

        def monotonic():
            return clock.now if getattr(clock.local, 'virtual', False) else real_monotonic()
        real_hold = http_service.ApiHandler._worker_hold
        real_pass = http_service.ApiHandler._worker_pass
        starts = []

        def hold(handler, *args, **kwargs):
            clock.enter()
            try:
                return real_hold(handler, *args, **kwargs)
            finally:
                clock.leave()

        def scan(handler, *args, **kwargs):
            if getattr(clock.local, 'virtual', False):
                starts.append(clock.now)
                result = real_pass(handler, *args, **kwargs)
                clock.advance(cost)
                return result
            return real_pass(handler, *args, **kwargs)
        since = self.worker_since()
        seen = self.clock_sleeps(clock)
        with mock.patch.object(time, 'monotonic', monotonic), \
                mock.patch.object(http_service.ApiHandler, '_worker_hold', hold), \
                mock.patch.object(http_service.ApiHandler, '_worker_pass', scan), \
                mock.patch.object(http_service.ApiHandler, 'WAIT_INTERVAL', interval):
            answer = self.worker('timeout=%d&since=%s' % (timeout, since))
        self.assertEqual(200, answer.status, answer.data)
        return starts, seen

    def test_no_two_scans_start_closer_than_the_floor(self):
        starts, _seen = self.schedule(0.5, 1)
        self.assertGreaterEqual(len(starts), 2)
        gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
        self.assertTrue(all(gap >= 0.5 - 1e-9 for gap in gaps), gaps)

    def test_a_short_timeout_ends_without_a_second_scan(self):
        starts, seen = self.schedule(5.0, 1)
        self.assertEqual((1, []), (len(starts), seen))


class R4TailBudget(Case):
    """R4: the read budget covers the whole pass, and native reads get the time that is left."""

    def test_a_pass_that_ends_past_its_budget_is_unavailable(self):
        since = self.worker_since()
        real = http_service.ApiHandler._notes_waking

        def slow(handler, *args, **kwargs):
            time.sleep(0.4)
            return real(handler, *args, **kwargs)
        with mock.patch.object(http_service.ApiHandler, 'WORKER_READ_BUDGET', 0.2), \
                mock.patch.object(http_service.ApiHandler, '_notes_waking', slow):
            status, retry, body = raw(self.port, WORKER + '?timeout=3&since=' + since, self.agent)
            plain = self.worker('since=' + since)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertEqual(200, plain.status, plain.data)

    def test_a_native_read_inside_a_budget_gets_only_the_time_left(self):
        backend = object.__new__(http_service.EndpointBackend)
        backend.python, backend.endpoint, backend.root = 'python3', 'endpoint.py', '/r'
        backend.authority_store, backend.authority_lock, backend.actor_namespace = '/s', '/l', 'http'
        backend.timeout = 150
        backend.service, backend.runner = mock.Mock(), None
        seen = []

        def run(argv, *, input, timeout, env=None):
            seen.append(timeout)
            return subprocess.CompletedProcess(argv, 0, '{}', '')
        with mock.patch('endpoint_process.run', run), \
                mock.patch('subprocess.run', side_effect=AssertionError('no group cleanup')):
            with http_service.native_read_deadline(time.monotonic() + 2.0):
                backend._ask('work', None, 'a', [], None, None, None, False, None, False, None, None)
        self.assertEqual(1, len(seen))
        self.assertLessEqual(seen[0], 2.0)


class R5GuidanceFailure(Case):
    """R5: a failed guidance read is unresolved coverage on a held read; the plain poll keeps its behaviour."""

    def test_a_failed_guidance_read_is_unavailable_on_a_hold(self):
        since = self.worker_since()
        failing = mock.Mock(side_effect=OSError('guidance store unreadable'))
        with mock.patch.object(http_service, 'serves_web_guidance', lambda: (True, True)), \
                mock.patch.object(self.backend, 'guidance_state', failing, create=True):
            status, retry, body = raw(self.port, WORKER + '?timeout=3&since=' + since, self.agent)
            plain = self.worker('since=' + since)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertTrue(failing.called)
        self.assertEqual(200, plain.status, plain.data)


class R6CoordinateFromThePass(Case):
    """R6 / F1: the plan-answer row uses the pass's coordinate set E, never a live check, and the binding holds it."""

    def test_the_worker_pass_makes_no_live_coordinate_check_and_binds_the_right(self):
        since = self.worker_since()
        task = self.mine('plan answer')
        agent = self.service.agent_wait_authority(self.service.authenticate(self.agent))[0]
        actor = agent.get('actor') or agent.get('id')
        real = http_service.ApiHandler._agent_project_tasks

        def rows(handler, project_id, many=False):
            read = real(handler, project_id, many)
            return dict(read, tasks=[dict(row, plan_answer_pending=True, next_actor_id=actor)
                                     if row.get('id') == task else row for row in read['tasks']])
        live = mock.Mock(side_effect=AssertionError('a live coordinate check outside the pass'))
        with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', rows), \
                mock.patch.object(http_service.ApiHandler, '_program_coordinates', live):
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertFalse(live.called)
        scope = self.service.agent_wait_authority(self.service.authenticate(self.agent))[1]
        rights = tuple((project, tuple(r for r in held if r[0] != http_auth.CAP_COORDINATE))
                       for project, held in scope[2])
        self.assertNotEqual(self.service.wait_binding(scope, 'worker'),
                            self.service.wait_binding(scope[:2] + (rights,) + scope[3:], 'worker'),
                            'the worker binding does not hold the coordinate right it used')


class R7DecisionPhaseWritesNothing(Case):
    """R7: the wait's authority decision never starts a save, even with an unsaved suspension waiting."""

    def test_no_suspension_save_inside_the_wait_decision(self):
        store = self.service.store
        inside = threading.local()
        saves = []
        real_authority = self.service.agent_wait_authority

        def authority(principal):
            inside.on = True
            try:
                return real_authority(principal)
            finally:
                inside.on = False

        def save_suspension():
            if getattr(inside, 'on', False):
                saves.append(1)
        with mock.patch.object(store, '_stat_fast_path', False), \
                mock.patch.object(store, '_suspended_unsaved', ['fixture']), \
                mock.patch.object(store, '_save_suspension', save_suspension), \
                mock.patch.object(self.service, 'agent_wait_authority', authority):
            answer = self.worker()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([], saves)


class R11NamedReviewAndOwnRecovery(Case):
    """R11: a held pass wakes a NAMED reviewer and recovers a known beyond-bound own move; unresolved coverage is
    still 503."""

    def owner_read(self, own=(), named=(), complete=True):
        return mock.patch.object(self.backend, 'agent_owner_rows',
                                 lambda project_id, actor: {'own': list(own), 'named': list(named),
                                                            'complete': complete}, create=True)

    def row(self, task, **fields):
        return dict({'id': task, 'title': 't', 'status': 'open', 'assignee': 'someone-else',
                     'review_state': 'awaiting-review', 'pending_review_items': 0}, **fields)

    def snapshot(self, rows, complete=True):
        return mock.patch.object(http_service.ApiHandler, '_agent_project_tasks',
                                 lambda handler, project_id, many=False: {'tasks': list(rows), 'complete': complete,
                                                                          'queue': {}})

    def test_a_named_reviewer_is_woken(self):
        since = self.worker_since()
        row = self.row('task-named')
        with self.snapshot([row]), self.owner_read(named=[dict(row, review_request=True)]):
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['changed'])
        self.assertEqual(['you'], [item.get('whose_move') for item in answer.data['items']])

    def test_a_known_beyond_bound_own_move_wakes(self):
        # r3 (M1c): only a worker that coordinates nothing here has its moves wholly in the owner read; a coordinator's
        # partial project is unavailable (test_wait_review_207r3.M1PartialCoverage.test_7c...).
        self.assertEqual(200, self.grant(method='DELETE').status)
        since = self.worker_since()
        own = self.row('task-own', assignee=self.agent_actor(), review_state='changes-requested',
                       pending_review_items=1)
        with self.snapshot([], complete=False), self.owner_read(own=[own]):
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['changed'])

    def test_unresolved_coverage_is_still_unavailable(self):
        since = self.worker_since()
        with self.snapshot([], complete=False), self.owner_read():
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)

    def agent_actor(self):
        agent = self.service.agent_wait_authority(self.service.authenticate(self.agent))[0]
        return agent.get('actor') or agent.get('id')


class MutantKills(Case):
    """agyjj F6 and the builder's note: GM1-GM4 by assertion, and W4/W9 by assertion rather than by error."""

    def test_gm1_each_later_worker_pass_opens_its_clock_before_its_authority(self):
        since = self.worker_since()
        events = []
        real_clock, real_authority = self.service.begin_request_clock, self.service.agent_wait_authority

        def clock(*args, **kwargs):
            events.append('clock')
            return real_clock(*args, **kwargs)

        def authority(principal):
            events.append('authority')
            return real_authority(principal)
        with mock.patch.object(self.service, 'begin_request_clock', clock), \
                mock.patch.object(self.service, 'agent_wait_authority', authority):
            answer = self.worker('timeout=1&since=' + since)
        self.assertGreaterEqual(answer.data['wait']['seconds'], 0)
        self.assertGreaterEqual(events.count('authority'), 3, events)     # entry, a later pass, final validation
        for index, event in enumerate(events):
            if event == 'authority':
                self.assertEqual('clock', events[index - 1], events)

    def test_gm2_leading_zero_timeouts_are_refused(self):
        since = self.worker_since()
        for value in ('00', '05'):
            with self.subTest(value=value):
                self.assertEqual(400, self.worker('timeout=%s&since=%s' % (value, since)).status)

    def second_holder(self, attribute, limit):
        second, second_id = self.agent_with_id('cora', 'Egret')
        second_since = self.worker_since(second)
        since = self.worker_since()
        entered, release, _seen = self.sleep_gate()
        with mock.patch.object(self.httpd, attribute, limit):
            thread, box = self.in_thread(lambda: self.worker('timeout=3&since=' + since))
            try:
                self.assertTrue(entered.wait(20))
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + second_since, second)
            finally:
                release.set()
            thread.join(20)
        self.assertEqual(200, box['answer'].status)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertTrue(self.free())

    def test_gm3_the_address_cap_refuses_a_second_credential_from_one_address(self):
        self.second_holder('address_limit', 3)            # wait places per address: 3 // 2 = 1

    def test_gm4_the_global_cap_follows_the_connection_limit(self):
        self.second_holder('connection_limit', 3)         # wait places in all: min(20, 3 // 2) = 1

    def test_w4_a_disabled_agent_gets_no_further_project_read(self):
        since = self.worker_since()
        entered, release, seen = self.sleep_gate()
        reads, disabled = [], threading.Event()
        real = http_service.ApiHandler._agent_project_tasks

        def counted(handler, project_id, many=False):
            if disabled.is_set():
                reads.append(project_id)
            return real(handler, project_id, many)
        with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', counted):
            thread, box = self.in_thread(lambda: self.worker('timeout=3&since=' + since))
            try:
                self.assertTrue(entered.wait(20))
                self.assertEqual(200, self.request('POST', '/v1/agents/%s/disable' % self.agent_id, {},
                                                   token=self.tokens['cora']).status)
                disabled.set()
            finally:
                release.set()
            thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual((401, [], 1), (box['answer'].status, reads, len(seen)))

    def test_w9_a_timeout_above_25_is_refused_before_any_hold(self):
        since = self.worker_since()
        with mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', lambda handler, seconds: False):
            self.assertEqual(400, self.worker('timeout=26&since=' + since).status)


class ActivityCase(handoff.HandoffCase):
    pass


class R8CloseAndPublication(ActivityCase):
    def test_a_close_before_publication_drops_and_counts_it(self):
        original = http_auth._Accepted

        def close_then_build(*fields):
            self.svc.stop_activity()
            return original(*fields)
        with mock.patch.object(http_auth, '_Accepted', close_then_build):
            accepted = self.accept(self.at(self.private(), self.base_moment + 1000))
        self.assertEqual((False, 0, 1), (accepted, len(self.candidates()),
                                         self.svc.activity_counters['dropped_closed']))


class R9DominatedCandidates(ActivityCase):
    def ordinary(self, moment):
        record = self.svc.state['credentials'][self.credential_id]
        stamp = self.private()._private_activity[0]._replace(moment=moment, raw=moment)
        with self.svc.store.lock:
            self.svc._observe_activity(stamp, record, True)

    def test_an_ordinary_winner_retires_the_older_accepted_candidate(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        self.ordinary(self.base_moment + 2000)
        self.fold()
        self.assertEqual(self.base_moment + 2000, self.last_used())
        self.assertEqual([], self.candidates())

    def test_a_late_older_candidate_is_retired(self):                       # agyjj F5
        self.accept(self.at(self.private(), self.base_moment + 2000))
        self.fold()
        self.accept(self.at(self.private(), self.base_moment + 1000))
        self.fold()
        self.assertEqual(self.base_moment + 2000, self.last_used())
        self.assertEqual([], self.candidates())


class R10ClockFailureCounted(ActivityCase):
    def test_a_fold_time_clock_failure_is_counted_and_kept(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        err = io.StringIO()
        with mock.patch.object(self.svc.store.records, 'activity_expiry_now', side_effect=OSError('clock')), \
                mock.patch('sys.stderr', err):
            self.fold()
        self.assertEqual(1, len(self.candidates()))
        self.assertEqual(1, self.svc.activity_counters['failed'])
        self.assertIn('activity save failed', err.getvalue())

    def test_a_pre_replace_clock_failure_is_counted_and_kept(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        real = self.svc.store.records.activity_expiry_now
        calls = []

        def second_fails():
            calls.append(1)
            if len(calls) == 2:
                raise OSError('clock')
            return real()
        with mock.patch.object(self.svc.store.records, 'activity_expiry_now', second_fails), \
                mock.patch('sys.stderr', io.StringIO()):
            self.fold()
        self.assertEqual(1, len(self.candidates()))
        self.assertEqual(1, self.svc.activity_counters['failed'])
        self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())


class F3PresenceGreatestRaw(conditions.T1gTwoCredentialsOfOneAgent):
    def test_reverse_completion_across_saves_in_both_orders(self):
        pass                                     # the inherited T1g runs in its own module

    def test_two_ordinary_credentials_across_a_backward_step(self):
        y_secret = self.second_credential()
        y = self.private(y_secret)
        y_id = y.credential_id
        self.age()
        self.age(y_id)
        raw_now = self.svc._raw_now()
        x_stamp = self.private()._private_activity[0]._replace(moment=self.base_moment + 2000, raw=raw_now + 2000)
        y_stamp = y._private_activity[0]._replace(moment=self.base_moment + 2001, raw=raw_now + 1000)
        with self.svc.store.lock:
            self.svc._observe_activity(x_stamp, self.svc.state['credentials'][self.credential_id], True)
            self.svc._observe_activity(y_stamp, self.svc.state['credentials'][y_id], True)
        self.fold()
        self.assertEqual(http_auth.now_iso(raw_now + 2000), self.seen())


class R12DeliveryGaps(ActivityCase):
    def ordinary(self, moment, principal=None):
        record = self.svc.state['credentials'][self.credential_id]
        stamp = (principal or self.private())._private_activity[0]._replace(moment=moment, raw=moment)
        with self.svc.store.lock:
            self.svc._observe_activity(stamp, record, True)

    def test_t1f_sampling_and_lock_order_inverted_both_orders(self):
        for first in ('ordinary', 'wait'):
            with self.subTest(first_sampled=first):
                self.setUp()
                self.age()
                # Request 1 samples its moment, then pauses before store.lock; request 2 samples later and goes first.
                one = self.at(self.private(), self.base_moment + 1000)
                two = self.at(self.private(), self.base_moment + 2000)
                if first == 'ordinary':
                    self.accept(two)
                    self.ordinary(self.base_moment + 1000, one)
                else:
                    self.ordinary(self.base_moment + 2000, two)
                    self.accept(one)
                self.fold()
                self.assertEqual(self.base_moment + 2000, self.last_used())
                self.tearDown()

    def test_t1f_a_failed_binding_never_replaces_the_valid_ordinary_use(self):
        self.age()
        self.ordinary(self.base_moment + 1000)
        self.accept(self.at(self.private(), self.base_moment + 2000), binding=('worker', 'not', 'current'))
        self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())

    def test_t1j_ack_a_not_due_candidate_arriving_during_the_save_coexists_with_the_acknowledgement(self):
        self.age()
        self.accept(self.at(self.private(), self.base_moment + 1000))
        late = self.at(self.private(), self.base_moment + 1030)
        real_write = self.svc.store._write

        def write():
            self.accept(late)                    # m3 arrives while m1's save is being written
            return real_write()
        with mock.patch.object(self.svc.store, '_write', write):
            self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())
        self.assertEqual([self.base_moment + 1030], [c.stamp.moment for c in self.candidates()])
        with self.svc.store.lock:
            self.svc._flush_activity(force=True, wait=0.0)
        self.assertEqual(self.base_moment + 1030, self.last_used())


class R12T4bOneSlowSave(conditions.T4aKeepAliveOfferNeverWaits):
    def test_the_next_request_on_the_connection_is_entered_while_the_lock_is_still_held(self):
        pass                                     # T4a runs in its own module

    def test_exactly_one_injected_slow_save_between_send_and_the_next_dispatch(self):
        service = self.service
        credential_id = service.authenticate(self.agent).credential_id
        with service.store.lock:
            credential = service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or service._expiry_now()) - 600
            service.store.save()
        slow = 0.6
        marks = {}
        saves = []
        real_write = service.store._write
        real_served = http_service.ApiHandler._dispatch_served

        def write():
            if 'sent' in marks and 'entered' not in marks:
                saves.append(1)
                time.sleep(slow)
            return real_write()

        real_send = http_service.ApiHandler._send_json

        def send(handler, status, body):
            result = real_send(handler, status, body)
            if handler.path.startswith('/v1/agents/me/wait'):
                # rc-207r2 s3 (R12 T4b): the clock starts when the reply's bytes are out, before the hand-off and
                # the offer, so time spent at publication is measured too.
                marks.setdefault('sent', time.monotonic())
            return result

        def served(handler, method):
            if 'sent' in marks:
                marks.setdefault('entered', time.monotonic())
            return real_served(handler, method)
        with mock.patch.object(service.store, '_write', write), \
                mock.patch.object(http_service.ApiHandler, '_send_json', send), \
                mock.patch.object(http_service.ApiHandler, '_dispatch_served', served):
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
            try:
                connection.request('GET', '/v1/agents/me/wait', headers={'Authorization': 'Bearer ' + self.agent})
                first = connection.getresponse()
                first.read()
                marks['read'] = time.monotonic()
                connection.request('GET', '/v1/agents/me/next', headers={'Authorization': 'Bearer ' + self.agent})
                second = connection.getresponse()
                second.read()
            finally:
                connection.close()
        self.assertEqual((200, 200), (first.status, second.status))
        self.assertEqual(1, len(saves), 'not exactly one save between the send and the next dispatch')
        interval = marks['entered'] - marks['sent']
        self.assertGreaterEqual(interval, slow - monotonic_slack())
        self.assertLess(interval, slow + 1.0, interval)
        self.assertLess(marks['read'] - marks['sent'], slow, 'the client waited for the save to get its reply')


def monotonic_slack():
    """kittrial-5bb.739: two ticks of time.monotonic, the tolerance on a lower bound timed around a sleep.

    Windows' monotonic clock (GetTickCount64 before Python 3.13) ticks every 15.625 ms, so an interval timed around
    time.sleep(0.6) can read short of it: 0.594 s (CI 49514804380, 50860927337, 50891169804), or one tick less again,
    0.578 s. The tick is the clock's own resolution; two of them are at least 0.032 s on Windows, and the tolerance is
    never more than the fixed ceiling of 0.05 s.
    """
    import os
    resolution = time.get_clock_info('monotonic').resolution
    return min(0.05, max(2 * resolution, 0.032 if os.name == 'nt' else 0.0))


class _ShortClock:
    """A stand-in for this module's `time`: monotonic only moves when the injected save sleeps, and each sleep of s
    seconds reads as s - short on it. The clock reports Windows' 15.625 ms tick on every host."""
    TICK = 0.015625

    def __init__(self, short):
        self.short = short
        self.now = 0.0
        self.lock = threading.Lock()

    def monotonic(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        with self.lock:
            self.now += seconds - self.short

    def get_clock_info(self, name):
        info = mock.NonCallableMock(spec=['resolution'])
        info.resolution = self.TICK
        return info


class R12T4bOneTickShort(R12T4bOneSlowSave):
    """kittrial-5bb.739: the slow-save pin runs on a clock that reads the injected 0.6 s save short: 0.594 s, as Windows
    CI measured it, or 0.578 s, one tick less again. The pin accepts both, and still refuses a shortfall beyond the
    0.05 s ceiling."""
    test_the_next_request_on_the_connection_is_entered_while_the_lock_is_still_held = None
    test_exactly_one_injected_slow_save_between_send_and_the_next_dispatch = None

    def pinned(self, short):
        bounds = []
        real = unittest.TestCase.assertGreaterEqual

        def spy(first, second, msg=None):
            bounds.append((first, second))
            return real(self, first, second, msg)
        with mock.patch(__name__ + '.time', _ShortClock(short)), \
                mock.patch.object(self, 'assertGreaterEqual', spy):
            R12T4bOneSlowSave.test_exactly_one_injected_slow_save_between_send_and_the_next_dispatch(self)
        self.assertEqual(1, len(bounds), bounds)
        return bounds[0]

    def test_an_interval_one_tick_short_of_the_injected_save_passes_the_pin(self):
        interval, floor = self.pinned(short=0.006)
        self.assertAlmostEqual(0.594, interval, places=9)
        self.assertLess(interval, 0.6, 'the bare bound would refuse this interval')
        self.assertLessEqual(floor, interval)
        self.assertGreaterEqual(floor, 0.6 - 0.05, 'the tolerance is above the fixed ceiling')

    def test_an_interval_two_ticks_short_of_the_injected_save_passes_the_pin(self):
        interval, floor = self.pinned(short=0.022)
        self.assertAlmostEqual(0.578, interval, places=9)
        self.assertLess(interval, 0.6 - _ShortClock.TICK, 'a tolerance of one tick would accept this interval too')
        self.assertLessEqual(floor, interval)
        self.assertGreaterEqual(floor, 0.6 - 0.05, 'the tolerance is above the fixed ceiling')

    def test_a_shortfall_beyond_the_ceiling_still_fails_the_pin(self):
        with self.assertRaisesRegex(AssertionError, 'not greater than or equal to'):
            self.pinned(short=0.06)

    # kittrial-18lv: two ticks of this resolution are 0.08 s, so only the fixed ceiling holds the slack at 0.05 s.
    COARSE_TICK = 0.04

    def test_the_slack_is_exactly_the_ceiling_when_two_ticks_exceed_it(self):
        with mock.patch.object(_ShortClock, 'TICK', self.COARSE_TICK), \
                mock.patch(__name__ + '.time', _ShortClock(0.0)):
            self.assertEqual(0.05, monotonic_slack())

    def test_a_shortfall_just_above_the_ceiling_fails_the_pin_on_a_coarse_clock(self):
        with mock.patch.object(_ShortClock, 'TICK', self.COARSE_TICK), \
                self.assertRaisesRegex(AssertionError, 'not greater than or equal to'):
            self.pinned(short=0.051)

    def test_a_shortfall_just_below_the_ceiling_passes_the_pin_on_a_coarse_clock(self):
        with mock.patch.object(_ShortClock, 'TICK', self.COARSE_TICK):
            interval, floor = self.pinned(short=0.049)
        self.assertAlmostEqual(0.551, interval, places=9)
        self.assertAlmostEqual(0.55, floor, places=9)
        self.assertLessEqual(floor, interval)


for _name in unittest.defaultTestLoader.getTestCaseNames(blocking.BlockingWaitTests):
    for _case in (Case,):
        if _name not in vars(_case) and _name.startswith('test_'):
            setattr(_case, _name, None)
for _name in unittest.defaultTestLoader.getTestCaseNames(handoff.HandoffCase):
    if _name.startswith('test_'):
        setattr(ActivityCase, _name, None)
for _name in unittest.defaultTestLoader.getTestCaseNames(conditions.T1gTwoCredentialsOfOneAgent):
    if _name.startswith('test_') and _name not in vars(F3PresenceGreatestRaw):
        setattr(F3PresenceGreatestRaw, _name, None)
for _name in unittest.defaultTestLoader.getTestCaseNames(conditions.T4aKeepAliveOfferNeverWaits):
    if _name.startswith('test_') and _name not in vars(R12T4bOneSlowSave):
        setattr(R12T4bOneSlowSave, _name, None)

if __name__ == '__main__':
    unittest.main()
