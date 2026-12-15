"""kittrial-5bb.207 r3: the r2 delta review (GLM/zcrev review-k207r2-glm.md 1d316a60, coordinator note 01a267cf).

M1 (R11/D4 false 200s, 7a-7d, unmocked owner reads), M2 (a real unreadable guidance block), M3 (an unentitled hold
rebuilt at final validation), M4 (pins for Z1, Z2, Z4, Z5, Z8, Z9), S1 (the clock after the renewed decision, Z3),
S3 (the coordinator rebuild's wait block, Z6). Every route item is driven through GET /v1/agents/me/wait.

The Rc2* classes answer the combined request rc-207r2 (01a268ae; codexrev review-k207r2-codexrev.md 1fa3ab5a with the
GLM review): m1 admission and one budget through final validation, m3 the wake-log budget per project, m4 the
endpoint guidance reader's own failure result, m6 the endpoint owner read unsubstituted, s1 the plan-answer row both
ways, s2 the close meeting the publisher at the mutex, s4 the largest valid timeout.
"""
import contextlib
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import guidance
import http_service
import owner_todos
import test_coordinator_blocking_wait as blocking
import test_http_agents
import test_wait_activity_handoff_207 as handoff
import test_wait_review_207r2 as r2
import waiting
import wake_log
import work
from test_wait_review_207r2 import Case, raw
from test_worker_hold_207 import WORKER


def actor_of(test, token=None):
    agent = test.service.agent_wait_authority(test.service.authenticate(token or test.agent))[0]
    return agent.get('actor') or agent.get('id')


class R3Case(Case):
    def snapshot(self, rows, complete=True):
        return mock.patch.object(http_service.ApiHandler, '_agent_project_tasks',
                                 lambda handler, project_id, many=False: {'tasks': list(rows), 'complete': complete,
                                                                          'queue': {}})

    def owner_read(self, own=(), named=(), complete=True, seen=None):
        def read(project_id, actor):
            if seen is not None:
                seen.append(project_id)
            return {'own': list(own), 'named': list(named), 'complete': complete}
        return mock.patch.object(self.backend, 'agent_owner_rows', read, create=True)

    def row(self, task, **fields):
        return dict({'id': task, 'title': 't', 'status': 'open', 'assignee': 'someone-else',
                     'review_state': 'awaiting-review', 'pending_review_items': 0}, **fields)

    def plan_row(self, task, actor):
        """Another actor's task whose coordinator owes a plan answer, the coordinator being this worker."""
        return self.row(task, review_state='none', plan_answer_pending=True, next_actor_id=actor)

    def uncoordinate(self):
        self.assertEqual(200, self.grant(method='DELETE').status)

    @contextlib.contextmanager
    def notes(self, notes):
        with mock.patch.object(http_service.ApiHandler, '_notes_waking',
                               lambda handler, principal, projects=(): list(notes)):
            yield


NOTE = {'id': 'note_1', 'to': {'project': None}, 'from': {'project': 'other'},
        'created_at': '2026-01-01T00:00:00Z', 'reply_to': None, 'thread': 'note_1'}


class M1PartialCoverage(R3Case):
    """M1: an incomplete snapshot or a truncated owner read never answers 'unchanged' or a false empty change."""

    def test_7a_an_unsettled_note_does_not_hide_an_incomplete_snapshot(self):
        self.uncoordinate()
        note = dict(NOTE, to={'project': self.project})
        with self.notes([note]):
            since = self.worker_since()
            with self.snapshot([], complete=False), self.owner_read():
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)

    def test_7a_an_unchanged_owner_reply_does_not_hide_an_incomplete_snapshot(self):
        """rc-207r2 m5 (b), after the rebase onto main: owner replies (main's _fold_owner_replies) move the
        fingerprint like a note, so they are judged with the snapshot's coverage too."""
        self.uncoordinate()
        reply = {'id': 'reply_1', 'project': self.project, 'todo': 'todo_1'}
        with mock.patch.object(owner_todos.OwnerTodos, 'read_replies',
                               lambda todos, principal, pointers=False, project=None: [dict(reply)]):
            since = self.worker_since()
            with self.snapshot([], complete=False), self.owner_read():
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)

    def test_7b_a_truncated_owner_read_for_a_named_review_is_unavailable(self):
        since = self.worker_since()
        with self.snapshot([self.row('task-other')]), self.owner_read(complete=False):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)

    def test_7c_a_plan_answer_move_past_the_bound_is_never_a_false_empty_change(self):
        actor = actor_of(self)
        plan = self.plan_row('task-plan', actor)
        with self.snapshot([plan]):
            baseline = self.worker()
        self.assertEqual(['task-plan'], [item['task'] for item in baseline.data['items']])
        with self.snapshot([plan], complete=False), self.owner_read():
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + baseline.data['fingerprint'],
                                      self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)

    def test_7d_the_endpoint_owner_read_keeps_the_move_fields(self):
        backend = object.__new__(http_service.EndpointBackend)
        row = {'task': 'task-own', 'title': 't', 'status': 'open', 'owner': 'agent-a', 'review_state': 'none',
               'contribution_id': None, 'pending_review_items': 0, 'plan_answer_pending': True,
               'next_actor_id': 'coordinator-c', 'claimable': False, 'due_at': '2026-12-20T00:00:00Z',
               'move_source': 'episode-1', 'move_needs_triage': False}
        named = dict(row, task='task-named', owner='agent-b', review_state='awaiting-review', review_request=True,
                     plan_answer_pending=False, next_actor_id=None)
        with mock.patch.object(http_service.EndpointBackend, '_whole_queue',
                               lambda self, project_id, filters=(), read=None: ({'items': [row, named]}, True)):
            read = backend.agent_owner_rows('p', 'agent-a')
        self.assertTrue(read['complete'])
        own = read['own'][0]
        for field in ('plan_answer_pending', 'next_actor_id', 'claimable', 'due_at', 'move_source',
                      'move_needs_triage'):
            self.assertEqual(row[field], own.get(field), field)
        move, _text, _next = work.move_decision(own['review_state'], own['id'], True,
                                                plan_wait=own.get('plan_answer_pending') is True)
        self.assertEqual('coordinator', move)
        self.assertEqual(['task-named'], [task['id'] for task in read['named']])

    def test_a_known_own_move_past_the_bound_wakes_through_the_real_owner_read(self):
        self.uncoordinate()
        since = self.worker_since()
        task = self.mine('beyond the bound')
        with self.snapshot([], complete=False):
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['changed'])
        self.assertIn(task, [item['task'] for item in answer.data['items']])

    def test_an_unchanged_partial_read_is_unavailable_through_the_real_owner_read(self):
        self.uncoordinate()
        self.mine('beyond the bound')
        since = self.worker_since()
        with self.snapshot([], complete=False):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)

    def test_a_named_review_wakes_through_the_real_owner_read(self):
        # kittrial-5bb.637 r22 (RULING Q1, Option 1A): carl is an independent owner from cora (Heron).
        second, _second_id = self.agent_with_id('carl', 'Egret')
        task = self.new_task('for review')
        base = self.base(task)
        self.assertEqual(200, self.request('POST', base + '/claim', {}, token=second).status)
        contributed = self.request('POST', base + '/reviews', {
            'operation': 'contribute', 'commit': test_http_agents.COMMIT, 'base_commit': test_http_agents.BASE,
            'bundle_sha256': test_http_agents.BUNDLE, 'summary': 'done'}, token=second)
        self.assertIn(contributed.status, (200, 201), contributed.data)
        since = self.worker_since()
        records = self.backend.state['contributions'][task]
        contribution = records[-1]['id']
        # The in-process backend's own invitation record (the HTTP route does not take request-review here); the
        # owner read below and the hold read it exactly as they read a canonical one.
        with self.service.store.lock:
            records.append({'id': 'req-review-1', 'task_id': task, 'kind': 'request-review',
                            'contribution_id': contribution, 'reviewer': actor_of(self), 'actor': 'olive',
                            'created_at': '2026-12-12T00:00:00Z'})
        self.assertIn(task, [row['id'] for row in self.backend.agent_owner_rows(self.project,
                                                                                actor_of(self))['named']])
        answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([(task, 'you')], [(item['task'], item['whose_move']) for item in answer.data['items']])


class M2GuidanceUnreadable(R3Case):
    """M2: the real guidance reader reports an unreadable store without raising; a hold treats it as unresolved."""

    def test_a_real_unreadable_guidance_block_is_unavailable_on_a_hold(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        (root / 'GUIDANCE.md').write_bytes(b'guidance\x00text')
        (root / '.guidance.json').write_text('{not json')
        actor = actor_of(self)
        self.assertIs(True, guidance.brief_block(root, actor).get('unreadable'))
        since = self.worker_since()
        with mock.patch.object(http_service, 'serves_web_guidance', lambda: (True, True)), \
                mock.patch.object(self.backend, 'guidance_state',
                                  lambda project_id, who: guidance.brief_block(root, who), create=True):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
            plain = self.worker('since=' + since)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertEqual(200, plain.status, plain.data)


class M3UnentitledRebuild(R3Case):
    """M3: an unentitled hold that gains a project before final validation is rebuilt as a held pass."""

    def test_an_unentitled_hold_gaining_an_incomplete_project_is_unavailable(self):
        self.unentitle()
        since = self.worker_since()
        real = http_service.ApiHandler._finalize_wait

        def regain(handler, ctx, status, response):
            answer = self.request('PATCH', '/v1/agents/%s' % self.agent_id, {'projects': [self.project]},
                                  token=self.tokens['cora'])
            self.assertEqual(200, answer.status, answer.data)
            return real(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', regain), \
                self.snapshot([], complete=False), self.owner_read(complete=False):
            status, retry, body = raw(self.port, WORKER + '?timeout=5&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)

    def test_an_unentitled_hold_gaining_a_project_answers_with_the_hold_contract(self):
        self.unentitle()
        since = self.worker_since()
        real = http_service.ApiHandler._finalize_wait

        def regain(handler, ctx, status, response):
            answer = self.request('PATCH', '/v1/agents/%s' % self.agent_id, {'projects': [self.project]},
                                  token=self.tokens['cora'])
            self.assertEqual(200, answer.status, answer.data)
            return real(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', regain):
            answer = self.worker('timeout=5&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        wait = answer.data.get('wait') or {}
        self.assertEqual(('soft', True), (wait.get('deadline_kind'), wait.get('blocked')), answer.data)
        self.assertEqual(self.backend_hold_cadence(), answer.data.get('manual_cadence'))

    @staticmethod
    def backend_hold_cadence():
        return http_service.ApiHandler.WORKER_HOLD_CADENCE


class M4Pins(R3Case):
    """M4: the r2 fixes pinned against the plausible wrong fixes Z1, Z2, Z4, Z5 and Z9."""

    def test_z1_a_held_rebuild_keeps_the_coverage_rule(self):
        since = self.worker_since()
        real = http_service.ApiHandler._agent_project_tasks
        real_finalize = http_service.ApiHandler._finalize_wait
        final, calls = threading.Event(), []

        def reads(handler, project_id, many=False):
            if not final.is_set():
                return real(handler, project_id, many)
            calls.append(project_id)          # the rebuild's read: incomplete, and the owner read cannot settle it
            return {'tasks': [], 'complete': False, 'queue': {}}

        def finalize(handler, ctx, status, response):
            final.set()
            handler._wait_scope_at_read = ('changed',)
            return real_finalize(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', reads), \
                mock.patch.object(http_service.ApiHandler, '_finalize_wait', finalize), \
                self.owner_read(complete=False):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertTrue(calls, 'the final validation never rebuilt the held answer')
        self.assertEqual((503, '5'), (status, retry), body)

    def test_z2_losing_the_last_project_leaks_nothing_of_the_earlier_pass(self):
        task = self.mine('held in pass one')
        since = self.worker_since()
        entered, release, seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.worker('timeout=5&since=' + since))
        try:
            self.assertTrue(entered.wait(20))
            self.unentitle()
        finally:
            release.set()
        thread.join(20)
        data = box['answer'].data
        self.assertEqual(200, box['answer'].status, data)
        self.assertNotIn(task, [item.get('task') for item in data.get('items') or []])
        self.assertNotIn('wait', data)
        self.assertNotIn('claiming', data)
        self.assertIs(True, data.get('changed'))

    def test_z4_a_held_read_runs_under_its_native_deadline(self):
        since = self.worker_since()
        real = http_service.ApiHandler._agent_project_tasks
        deadlines = []

        def read(handler, project_id, many=False):
            deadlines.append((http_service._NATIVE_READ_DEADLINE.get(), time.monotonic()))
            return real(handler, project_id, many)
        with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', read):
            plain = self.worker('since=' + since)
            self.assertEqual(200, plain.status)
            self.assertEqual([None], [deadline for deadline, _at in deadlines])
            del deadlines[:]
            held = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, held.status, held.data)
        self.assertTrue(deadlines)
        for deadline, at in deadlines:
            self.assertIsNotNone(deadline)
            self.assertLessEqual(deadline - at, http_service.ApiHandler.WORKER_READ_BUDGET)

    def test_z5_a_plan_answer_owed_by_this_coordinator_wakes_and_leaves_with_the_grant(self):
        actor = actor_of(self)
        since = self.worker_since()
        plan = self.plan_row('task-plan', actor)
        with self.snapshot([plan]):
            woken = self.worker('timeout=1&since=' + since)
            self.uncoordinate()
            after = self.worker('timeout=1&since=' + woken.data['fingerprint'])
        self.assertEqual(200, woken.status, woken.data)
        self.assertEqual([('task-plan', 'you')], [(item['task'], item['whose_move']) for item in woken.data['items']])
        self.assertEqual(200, after.status, after.data)
        self.assertEqual([], after.data['items'])
        self.assertIs(True, after.data['changed'])

    @contextlib.contextmanager
    def revoked_at_final_validation(self):
        real_finalize = http_service.ApiHandler._finalize_wait
        real_authority = self.service.agent_wait_authority
        final = threading.local()

        def authority(principal):
            if getattr(final, 'on', False):
                raise http_service.HttpError(401, 'unauthorized', 'revoked before final validation')
            return real_authority(principal)

        def finalize(handler, ctx, status, response):
            final.on = True
            try:
                return real_finalize(handler, ctx, status, response)
            finally:
                final.on = False
        with mock.patch.object(self.service, 'agent_wait_authority', authority), \
                mock.patch.object(http_service.ApiHandler, '_finalize_wait', finalize):
            yield

    def test_z9_a_busy_refusal_still_meets_the_final_authority(self):
        since = self.worker_since()
        with self.occupied(), self.revoked_at_final_validation():
            status, retry, body = raw(self.port, WORKER + '?timeout=3&since=' + since, self.agent)
        self.assertEqual((401, None), (status, retry), body)

    def test_z9_an_input_refusal_still_meets_the_final_authority(self):
        since = self.worker_since()
        with self.revoked_at_final_validation():
            status, _retry, body = raw(self.port, WORKER + '?timeout=26&since=' + since, self.agent)
        self.assertEqual(401, status, body)


class S1ClockAfterTheDecision(R3Case):
    """S1: no later scan starts once the deadline has passed, whether the sleep or the renewed decision ran long."""

    def schedule(self, timeout, overshoot=0.0, decision=0.0, cost=0.1, interval=5.0):
        clock = blocking.ServerClock()
        real_monotonic = time.monotonic

        def monotonic():
            return clock.now if getattr(clock.local, 'virtual', False) else real_monotonic()
        real_hold = http_service.ApiHandler._worker_hold
        real_pass = http_service.ApiHandler._worker_pass
        real_authority = self.service.agent_wait_authority
        starts, sleeps, decisions = [], [], []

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

        def sleep(handler, seconds):
            sleeps.append(seconds)
            clock.charge(seconds + overshoot)
            return True

        def authority(principal):
            if getattr(clock.local, 'virtual', False):
                decisions.append(clock.now)
                clock.advance(decision)
            return real_authority(principal)
        since = self.worker_since()
        with mock.patch.object(time, 'monotonic', monotonic), \
                mock.patch.object(http_service.ApiHandler, '_worker_hold', hold), \
                mock.patch.object(http_service.ApiHandler, '_worker_pass', scan), \
                mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', sleep), \
                mock.patch.object(self.service, 'agent_wait_authority', authority), \
                mock.patch.object(http_service.ApiHandler, 'WAIT_INTERVAL', interval):
            answer = self.worker('timeout=%d&since=%s' % (timeout, since))
        self.assertEqual(200, answer.status, answer.data)
        self.decisions = decisions
        return starts, sleeps, answer.data

    def test_a_sleep_that_overshoots_the_deadline_starts_no_scan(self):
        starts, sleeps, data = self.schedule(10, overshoot=5.0)
        self.assertEqual((1, 1), (len(starts), len(sleeps)), starts)
        self.assertEqual([], self.decisions, 'a renewed decision after the deadline had passed')
        self.assertIs(True, data['wait']['timed_out'])

    def test_a_renewed_decision_past_the_deadline_starts_no_scan(self):
        starts, sleeps, data = self.schedule(10, decision=6.0)
        self.assertEqual((1, 1), (len(starts), len(sleeps)), starts)
        self.assertIs(True, data['wait']['timed_out'])

    def test_a_decision_within_the_deadline_still_scans(self):
        starts, _sleeps, _data = self.schedule(10, decision=1.0)
        self.assertEqual(2, len(starts), starts)


class S3CoordinatorRebuild(R3Case):
    """S3: a held coordinator answer rebuilt at final validation keeps its wait block (Z6)."""

    def test_a_rebuilt_coordinator_hold_keeps_its_wait_block(self):
        since = self.baseline()['fingerprint']
        with self.churn():
            answer = self.wait(query='&comments=others&timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, (answer.data.get('wait') or {}).get('blocked'), answer.data)


class S2T1fBarrier(handoff.HandoffCase):
    """S2 (amendment v5's T1f): request 1 samples its moment and pauses before store.lock; request 2 samples a later
    moment, takes the lock first and gets the lower seq. In both orders of form the greater moment is written."""

    def inverted(self, one_private):
        self.age()
        sampled, released = threading.Event(), threading.Event()
        local = threading.local()
        locked = []
        real_expiry, real_refresh = self.svc._expiry_now, self.svc.store.refresh_authority
        moments = {'one': self.base_moment + 1000, 'two': self.base_moment + 2000}

        def expiry():
            role = getattr(local, 'role', None)
            if role is None:
                return real_expiry()
            if role == 'one' and not released.is_set():
                sampled.set()
                self.assertTrue(released.wait(10))
            return moments[role]

        def refresh(*args, **kwargs):
            role = getattr(local, 'role', None)
            if role is not None and role not in locked:
                locked.append(role)
            return real_refresh(*args, **kwargs)
        principals = {}

        def run(role, private):
            local.role = role
            try:
                principals[role] = self.svc.authenticate(self.agent, private_activity=private)
            finally:
                local.role = None
        # The ordinary use is not written on its own reply (as when the store is busy), so both uses meet in ONE fold,
        # where the order of their locks must not decide.
        with mock.patch.object(self.svc, '_expiry_now', expiry), \
                mock.patch.object(self.svc.store, 'refresh_authority', refresh), \
                mock.patch.object(self.svc, '_flush_activity', lambda *args, **kwargs: None):
            thread = threading.Thread(target=run, args=('one', one_private), daemon=True)
            thread.start()
            self.assertTrue(sampled.wait(10))
            run('two', not one_private)
            released.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(['two', 'one'], locked)          # the later moment took the lock first: the lower seq
        private = principals['one' if one_private else 'two']
        self.assertEqual(moments['one' if one_private else 'two'], private._private_activity[0].moment)
        self.assertIn(('credential', self.credential_id), self.svc._pending_activity)
        self.assertTrue(self.accept(private))
        self.fold()
        self.assertEqual(self.base_moment + 2000, self.last_used())

    def test_the_held_reply_samples_first_and_locks_last(self):
        self.inverted(one_private=True)

    def test_the_ordinary_request_samples_first_and_locks_last(self):
        self.inverted(one_private=False)



class Rc2M1AdmissionAndOneBudget(R3Case):
    """rc-207r2 m1: a held answer rebuilt at final validation reads inside a wait place, the rebuilds of one reply
    share one read budget, and an unchanged rebuild still says it timed out."""

    def observed_passes(self):
        reads = []
        real = http_service.ApiHandler._worker_pass

        def observe(handler, *args, **kwargs):
            with self.slots._lock:
                reads.append((self.slots._total, kwargs.get('budget')))
            return real(handler, *args, **kwargs)
        return reads, mock.patch.object(http_service.ApiHandler, '_worker_pass', observe)

    def test_a_rebuilt_held_pass_reads_inside_a_wait_place(self):
        since = self.worker_since()
        reads, observing = self.observed_passes()
        with self.churn(), observing:
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertGreaterEqual(len(reads), 2, reads)
        self.assertEqual({1}, {total for total, _budget in reads}, reads)
        self.assertTrue(self.free())

    def test_gaining_the_first_project_at_final_validation_reads_inside_a_wait_place(self):
        self.unentitle()
        since = self.worker_since()
        real = http_service.ApiHandler._finalize_wait

        def regain(handler, ctx, status, response):
            answer = self.request('PATCH', '/v1/agents/%s' % self.agent_id, {'projects': [self.project]},
                                  token=self.tokens['cora'])
            self.assertEqual(200, answer.status, answer.data)
            return real(handler, ctx, status, response)
        reads, observing = self.observed_passes()
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', regain), observing, \
                self.snapshot([], complete=False), self.owner_read(complete=False):
            status, retry, body = raw(self.port, WORKER + '?timeout=5&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertEqual([1], [total for total, budget in reads if budget is not None], reads)
        self.assertTrue(self.free())

    def test_the_rebuilds_of_one_reply_share_one_read_budget(self):
        since = self.worker_since()
        real_rebuild = http_service.ApiHandler._worker_rebuild
        real_pass = http_service.ApiHandler._worker_pass
        final, budgets = threading.Event(), []

        def observe(handler, *args, **kwargs):
            if final.is_set():
                budgets.append(kwargs.get('budget'))
            return real_pass(handler, *args, **kwargs)

        def rebuild(handler, *args, **kwargs):
            final.set()
            try:
                return real_rebuild(handler, *args, **kwargs)
            finally:
                handler._wait_scope_at_read = ('changed',)      # the scope moves again before each check
        with self.churn(), mock.patch.object(http_service.ApiHandler, '_worker_rebuild', rebuild), \
                mock.patch.object(http_service.ApiHandler, '_worker_pass', observe):
            status, _retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual(503, status, body)
        self.assertEqual(3, len(budgets), budgets)
        self.assertEqual(1, len(set(budgets)), budgets)
        self.assertTrue(self.free())

    def test_an_unchanged_rebuilt_hold_says_it_timed_out(self):
        since = self.worker_since()
        with self.churn():
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(False, answer.data['changed'])
        self.assertIs(True, answer.data['wait']['timed_out'], answer.data)


class Rc2M3WakeLogBudget(R3Case):
    """rc-207r2 m3: once a pass's budget is spent, no later project's wake-log lookup or observation starts."""

    def spend(self, at):
        """A hold over two projects whose wake-log ``at`` ('dir' or 'observe') of the first spends the budget."""
        beta = self.create_project(self.admin, 'Beta')
        self.assertEqual(200, self.member('cora', 'coordinator', project=beta, token=self.admin).status)
        token, _agent_id = self.agent_with_id('cora', 'Two', projects=[self.project, beta])
        since = self.worker_since(token)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        offset, io = [0.0], []
        real_monotonic = time.monotonic

        def spent(kind, project):
            io.append((kind, project))
            if kind == at:
                offset[0] += http_service.ApiHandler.WORKER_READ_BUDGET + 1

        def directory(project_id):
            spent('dir', project_id)
            return Path(holder.name) / project_id

        def observe(project_dir, *args, **kwargs):
            spent('observe', project_dir.name)
            return []
        with mock.patch.object(time, 'monotonic', lambda: real_monotonic() + offset[0]), \
                mock.patch.object(self.backend, 'wake_project_dir', directory, create=True), \
                mock.patch.object(wake_log, 'observe', observe):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, token)
        self.assertEqual((503, '5'), (status, retry), body)
        return io

    def test_no_wake_log_io_for_a_later_project_once_an_observation_spent_the_budget(self):
        io = self.spend('observe')
        self.assertEqual(['dir', 'observe'], [kind for kind, _project in io], io)
        self.assertEqual(1, len({project for _kind, project in io}), io)

    def test_no_observation_once_the_directory_lookup_spent_the_budget(self):
        io = self.spend('dir')
        self.assertEqual(['dir'], [kind for kind, _project in io], io)


class Rc2M4CanonicalGuidance(R3Case):
    """rc-207r2 m4: the endpoint backend's own guidance reader, unsubstituted, failing its text read (OSError)."""

    def test_the_endpoint_guidance_reader_failing_its_text_read_is_unavailable_on_a_hold(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        endpoint = object.__new__(http_service.EndpointBackend)
        endpoint.root = holder.name
        project_path = Path(holder.name) / 'projects' / self.project
        project_path.mkdir(parents=True)
        guidance.write_guidance(project_path, 'Read the plan before you start.', 'operator-1')
        actor = actor_of(self)
        self.assertFalse(endpoint.guidance_state(self.project, actor).get('unreadable'))
        since = self.worker_since()
        with mock.patch.object(guidance, 'read_text', side_effect=OSError('injected text read failure')):
            self.assertIs(True, endpoint.guidance_state(self.project, actor).get('unreadable'))
            with mock.patch.object(http_service, 'serves_web_guidance', lambda: (True, True)), \
                    mock.patch.object(self.backend, 'guidance_state', endpoint.guidance_state, create=True):
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
                plain = self.worker('since=' + since)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('items', body)
        self.assertEqual(200, plain.status, plain.data)


class Rc2M6ProductionOwnerReads(R3Case):
    """rc-207r2 m6: the endpoint owner read runs unsubstituted under the hold (only its process boundary, _run, is a
    canned `work --owner` page), so a held row's plan-answer fields decide its move. The in-process adapter is the one
    M1PartialCoverage.test_a_named_review_wakes_through_the_real_owner_read runs."""

    def test_the_endpoint_owner_read_runs_unsubstituted_under_the_hold(self):
        self.uncoordinate()
        actor = actor_of(self)
        endpoint = object.__new__(http_service.EndpointBackend)
        endpoint.actor_namespace = 'service'
        calls = []
        base = {'title': 't', 'status': 'open', 'owner': actor, 'review_state': 'none', 'contribution_id': None,
                'pending_review_items': 0}
        page = {'items': [dict(base, task='task-mine'),
                          dict(base, task='task-plan', plan_answer_pending=True, next_actor_id='coordinator-c')],
                'next_offset': None, 'total': 2}

        def run(action, project_id, namespace, args):
            calls.append((action, project_id, list(args)))
            return page
        endpoint._run = run
        since = self.worker_since()
        with self.snapshot([], complete=False), \
                mock.patch.object(self.backend, 'agent_owner_rows', endpoint.agent_owner_rows, create=True):
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['task-mine'], [item['task'] for item in answer.data['items']], answer.data)
        self.assertTrue(calls, 'the endpoint owner read never ran')
        self.assertEqual(('work', self.project), calls[0][:2])
        self.assertIn('--owner', calls[0][2])


class Rc2S1PlanAnswerRowBothWays(R3Case):
    """rc-207r2 s1 (R6): the plan-answer row follows the pass's coordinate right both ways, and the slot is freed."""

    def test_the_plan_answer_row_follows_the_coordinate_grant_both_ways(self):
        actor = actor_of(self)
        plan = self.plan_row('task-plan', actor)
        with self.snapshot([]):
            since = self.worker_since()
        with self.snapshot([plan]):
            granted = self.worker('timeout=1&since=' + since)
            self.assertTrue(self.free())
            self.uncoordinate()
            revoked = self.worker('timeout=1&since=' + granted.data['fingerprint'])
        self.assertEqual(200, granted.status, granted.data)
        self.assertEqual([('task-plan', 'you')],
                         [(item['task'], item['whose_move']) for item in granted.data['items']])
        self.assertEqual(200, revoked.status, revoked.data)
        self.assertEqual(([], True), (revoked.data['items'], revoked.data['changed']))
        self.assertTrue(self.free())


class Rc2S2CloseMeetsThePublisherAtTheMutex(r2.ActivityCase):
    """rc-207r2 s2 (R8): the publisher has built its candidate and waits for the mutex when shutdown closes
    admission; it must read closure under the mutex, so the use is dropped and counted, never published."""

    def test_a_close_while_the_publisher_waits_for_the_mutex_drops_it(self):
        real = self.svc._accepted_lock
        arrived, proceed = threading.Event(), threading.Event()
        publisher = {}

        class Gate:
            def __enter__(gate):
                if threading.current_thread() is publisher.get('thread'):
                    arrived.set()
                    proceed.wait(10)
                real.acquire()
                return gate

            def __exit__(gate, *exc):
                real.release()
                return False

            def acquire(gate, *args, **kwargs):
                return real.acquire(*args, **kwargs)

            def release(gate):
                return real.release()
        principal = self.at(self.private(), self.base_moment + 1000)
        result = {}

        def publish():
            result['accepted'] = self.accept(principal)
        with mock.patch.object(self.svc, '_accepted_lock', Gate()):
            thread = threading.Thread(target=publish, daemon=True)
            publisher['thread'] = thread
            thread.start()
            self.assertTrue(arrived.wait(10))
            self.svc.stop_activity()
            proceed.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual((False, 0, 1), (result.get('accepted'), len(self.candidates()),
                                         self.svc.activity_counters['dropped_closed']))


class Rc2S4TimeoutUpperBound(R3Case):
    """rc-207r2 s4: 25 is a valid hold (200 with its wait block); 26 is refused."""

    def test_25_holds_and_26_is_refused(self):
        since = waiting.digest(['an older cursor'])
        held = self.worker('timeout=25&since=' + since)
        self.assertEqual(200, held.status, held.data)
        self.assertEqual(('soft', True), (held.data['wait']['deadline_kind'], held.data['wait']['blocked']))
        self.assertEqual(400, self.worker('timeout=26&since=' + since).status)
        self.assertTrue(self.free())


if __name__ == '__main__':
    unittest.main()
