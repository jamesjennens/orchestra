"""kittrial-5bb.207 plan steps 3-4 (VERIFIED plan 2 alternative B, D3 and D4; the 12-07 plan, C2 and C3): the opt-in
WORKER hold, GET /v1/agents/me/wait?timeout=N&since=FINGERPRINT on the worker form.

- No timeout, timeout=0, or no usable since: the worker form answers exactly as it always has (C3), never sleeps.
- timeout 1..25 with a usable since: a SOFT deadline, a 5 s quiet scan floor, a 30 s per-pass read budget. The reply
  says so (deadline_kind 'soft'). Each pass re-decides authority (one read-only decision phase) and clears the request's
  read memos. A failed budget or an incomplete read is an explicit 503, never an unchanged answer.
- D3: the shared per-credential admission is taken BEFORE any project work; busy is 503 with Retry-After 5 and no task
  data. The slot is released on every exit.
- Condition 3: nothing is held while the hold sleeps. Condition 2: two callers of different rights on one project each
  see only their own rows.

Real HTTP over the in-process backend.
"""
import http.client
import threading
import time
import unittest
from unittest import mock

import http_service
import test_coordinator_blocking_wait as blocking

WORKER = '/v1/agents/me/wait'


class WorkerHoldCase(blocking.BlockingWaitTests):
    def setUp(self):
        super().setUp()
        self.slots = http_service.WaitSlots()
        patcher = mock.patch.object(http_service.ApiHandler, '_wait_slots', self.slots)
        patcher.start()
        self.addCleanup(patcher.stop)

    def worker(self, query='', token=None):
        return self.request('GET', WORKER + ('?' + query if query else ''), token=token or self.agent)

    def worker_since(self, token=None):
        answer = self.worker(token=token)
        self.assertEqual(200, answer.status, answer.data)
        return answer.data['fingerprint']

    def mine(self, title='your move', token=None):
        """A new task the agent claims: a row that is the agent's own (it holds it)."""
        task = self.new_task(title)
        claimed = self.request('POST', self.base(task) + '/claim', {}, token=token or self.agent)
        self.assertEqual(200, claimed.status, claimed.data)
        return task

    def free(self):
        with self.slots._lock:
            return self.slots._total == 0 and not self.slots._by_key


class LegacyTests(WorkerHoldCase):
    @staticmethod
    def stable(body):
        return {key: value for key, value in body.items() if key != 'generated_at'}

    def test_without_a_hold_the_worker_form_answers_as_today_and_never_sleeps(self):
        self.mine()
        since = self.worker_since()
        entered, release, seen = self.sleep_gate()
        release.set()
        plain = self.worker()
        for query in ('timeout=0', 'timeout=0&since=' + since, 'since=' + since, 'timeout=5',
                      'timeout=5&since=not-a-fingerprint'):
            with self.subTest(query=query):
                answer = self.worker(query)
                self.assertEqual(200, answer.status, answer.data)
                self.assertNotIn('wait', answer.data)
                expected = dict(self.stable(plain.data))
                if 'since=' + since in query:
                    expected['changed'] = False
                self.assertEqual(expected, self.stable(answer.data))
        self.assertEqual([], seen, 'a no-hold worker read slept')
        self.assertTrue(self.free())

    def test_bad_timeouts_are_refused(self):
        since = self.worker_since()
        for value in ('abc', '26', '-1', '1.5', '0026'):
            with self.subTest(value=value):
                answer = self.worker('timeout=%s&since=%s' % (value, since))
                self.assertEqual(400, answer.status, answer.data)
                self.assertNotIn('items', answer.data)
        self.assertEqual(400, self.worker('timeout=1&timeout=2&since=' + since).status)


class HoldTests(WorkerHoldCase):
    def test_it_holds_until_its_own_move_changes_and_nothing_is_held_while_it_sleeps(self):
        since = self.worker_since()
        entered, release, seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.worker('timeout=20&since=' + since))
        try:
            self.assertTrue(entered.wait(20), 'the worker hold never slept between passes')
            self.assertTrue(thread.is_alive())
            # Condition 3: the store lock is free and an ordinary write completes while the hold sleeps.
            self.assertTrue(self.service.store.lock.acquire(timeout=1))
            self.service.store.lock.release()
            self.mine('now your move')
        finally:
            release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        answer = box['answer']
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['changed'])
        self.assertNotEqual(since, answer.data['fingerprint'])
        self.assertEqual({'blocked': True, 'timed_out': False, 'deadline_kind': 'soft'},
                         {key: answer.data['wait'][key] for key in ('blocked', 'timed_out', 'deadline_kind')})
        self.assertEqual(30, answer.data['wait']['read_budget_seconds'])
        self.assertEqual(1, len(seen))
        self.assertTrue(self.free(), 'the hold did not release its slot')

    def test_the_timeout_answers_unchanged_with_the_callers_fingerprint(self):
        since = self.worker_since()
        answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(False, answer.data['changed'])
        self.assertEqual(since, answer.data['fingerprint'])
        self.assertIs(True, answer.data['wait']['timed_out'])
        self.assertEqual('soft', answer.data['wait']['deadline_kind'])
        self.assertTrue(self.free())

    def test_a_change_already_there_answers_at_once_without_sleeping(self):
        since = self.worker_since()
        self.mine('already there')
        entered, release, seen = self.sleep_gate()
        release.set()
        answer = self.worker('timeout=20&since=' + since)
        self.assertIs(True, answer.data['changed'])
        self.assertIs(False, answer.data['wait']['timed_out'])
        self.assertEqual([], seen)

    def test_each_pass_re_decides_authority_and_a_disabled_agent_ends_it_with_the_ordinary_refusal(self):
        since = self.worker_since()
        entered, release, _seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.worker('timeout=20&since=' + since))
        try:
            self.assertTrue(entered.wait(20))
            self.assertEqual(200, self.request('POST', '/v1/agents/%s/disable' % self.agent_id, {},
                                               token=self.tokens['cora']).status)
        finally:
            release.set()
        thread.join(20)
        self.assertEqual(401, box['answer'].status, box['answer'].data)   # the ordinary refusal of a fresh request
        self.assertNotIn('items', box['answer'].data)
        self.assertTrue(self.free())

    def test_each_later_pass_clears_the_request_read_memo(self):
        since = self.worker_since()
        reads = []
        real = http_service.ApiHandler._review_queue

        def counted(handler, project_id, *args, **kwargs):
            reads.append(project_id)
            return real(handler, project_id, *args, **kwargs)
        # The in-process backend's project read (the endpoint backend's is agent_snapshot, the same memo).
        with mock.patch.object(http_service.ApiHandler, '_review_queue', counted):
            answer = self.worker('timeout=1&since=' + since)
        self.assertIs(True, answer.data['wait']['timed_out'])
        self.assertGreaterEqual(len(reads), 2, 'a later pass reused the first pass\'s memo instead of reading again')

    def test_an_answered_hold_hands_off_its_use_and_is_written(self):
        credential_id = self.service.authenticate(self.agent).credential_id
        with self.service.store.lock:
            credential = self.service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()
        offered = threading.Event()
        real_offer = self.service.offer_activity

        def offer():
            try:
                return real_offer()
            finally:
                offered.set()
        self.service.offer_activity = offer
        since = self.worker_since()
        offered.clear()
        answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status)
        self.assertTrue(offered.wait(10), 'an answered worker hold did not offer its use')


class AdmissionTests(WorkerHoldCase):
    def test_a_second_hold_of_the_same_credential_is_503_busy_before_any_project_work(self):
        since = self.worker_since()
        entered, release, _seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.worker('timeout=3&since=' + since))
        try:
            self.assertTrue(entered.wait(20))
            reads = []
            real = http_service.ApiHandler._agent_project_tasks

            def counted(handler, project_id, many=False):
                reads.append(project_id)
                return real(handler, project_id, many)
            with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', counted):
                connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
                connection.request('GET', WORKER + '?timeout=20&since=' + since,
                                   headers={'Authorization': 'Bearer ' + self.agent})
                response = connection.getresponse()
                body = response.read().decode()
                connection.close()
            self.assertEqual(503, response.status, body)
            self.assertEqual('5', response.getheader('Retry-After'))
            self.assertIn('"busy"', body)
            self.assertNotIn('"items"', body)
            self.assertNotIn('"fingerprint"', body)
            self.assertEqual([], reads, 'the busy reply did project work before admission')
            # A poll without a hold is never refused for capacity.
            self.assertEqual(200, self.worker('since=' + since).status)
        finally:
            release.set()
        thread.join(20)
        self.assertEqual(200, box['answer'].status)
        self.assertTrue(self.free())

    def test_the_worker_and_coordinator_holds_share_one_slot_per_credential(self):
        since = self.worker_since()
        coordinator_since = self.baseline()['fingerprint']
        entered, release, _seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.worker('timeout=3&since=' + since))
        try:
            self.assertTrue(entered.wait(20))
            answer = self.wait(query='&comments=others&timeout=20&since=' + coordinator_since)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual({'blocked': False, 'reason': 'busy'}, answer.data['wait'])
        finally:
            release.set()
        thread.join(20)
        self.assertTrue(self.free())


class ReadBudgetTests(WorkerHoldCase):
    def test_a_pass_over_its_read_budget_is_an_explicit_503_and_frees_the_slot(self):
        since = self.worker_since()
        real = http_service.ApiHandler._agent_project_tasks

        def slow(handler, project_id, many=False):
            time.sleep(0.05)
            return real(handler, project_id, many)
        with mock.patch.object(http_service.ApiHandler, 'WORKER_READ_BUDGET', 0.01), \
                mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', slow):
            held = self.worker('timeout=5&since=' + since)
            plain = self.worker('since=' + since)
        self.assertEqual(503, held.status, held.data)
        self.assertNotIn('items', held.data)
        self.assertNotIn('fingerprint', held.data)
        self.assertEqual(200, plain.status, 'the budget applies to the opt-in hold only')
        self.assertTrue(self.free())

    def test_an_incomplete_read_is_never_an_unchanged_hold(self):
        since = self.worker_since()
        real = http_service.ApiHandler._agent_project_tasks

        def truncated(handler, project_id, many=False):
            return dict(real(handler, project_id, many), complete=False)
        with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', truncated):
            held = self.worker('timeout=5&since=' + since)
            plain = self.worker('since=' + since)
        self.assertEqual(503, held.status, held.data)
        self.assertNotIn('items', held.data)
        self.assertEqual(200, plain.status, 'the legacy poll keeps its answer')
        self.assertTrue(self.free())


class RightsTests(WorkerHoldCase):
    def test_two_callers_of_different_rights_on_one_project_each_see_only_their_own_rows(self):
        # Heron is the agent of cora (a coordinator); Plover the agent of carl (a contributor).
        other_agent, _other_id = self.agent_with_id('carl', 'Plover')
        mine = self.worker_since()
        theirs = self.worker_since(other_agent)
        own = self.mine('heron holds this')
        their_task = self.mine('plover holds this', token=other_agent)
        held_mine = self.worker('timeout=1&since=' + mine)
        held_theirs = self.worker('timeout=1&since=' + theirs, token=other_agent)
        self.assertEqual(200, held_mine.status, held_mine.data)
        self.assertEqual(200, held_theirs.status, held_theirs.data)
        rows_mine = [row.get('task') for row in held_mine.data.get('items') or []]
        rows_theirs = [row.get('task') for row in held_theirs.data.get('items') or []]
        self.assertIn(own, rows_mine)
        self.assertNotIn(their_task, rows_mine)
        self.assertIn(their_task, rows_theirs)
        self.assertNotIn(own, rows_theirs)
        self.assertTrue(self.free())

for name in unittest.defaultTestLoader.getTestCaseNames(blocking.BlockingWaitTests):
    for case in (WorkerHoldCase, LegacyTests, HoldTests, AdmissionTests, ReadBudgetTests, RightsTests):
        if name not in vars(case) and name.startswith('test_'):
            setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
