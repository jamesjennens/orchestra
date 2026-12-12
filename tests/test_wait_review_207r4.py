"""kittrial-5bb.207 r4: the r3 delta review (rc-207r3 01a26ab9; codexrev review-k207r3-codexrev.md d68a473d, GLM
review-k207r3-glm.md b0167694).

M1 the wake-log budget is checked after the per-project projection, immediately before the observation; M2 one
normalization for the facts a wait fingerprints, whichever endpoint converter read the row; M3 an owned row the
partial project page still shows but the owner read omits is unresolved, a 503; S2 pins for six plausible wrong fixes
(elapsed time on first-project gain, completion and scope restored on the late-decision break, a busy wait place at
rebuild, the partial comparison on a copy, the entitled-to-unentitled return, the whole coordinator wait block); S3 a
wait answers only the owner replies of its own decision's note set N, the set its final validation compares.
Every route item is driven through GET /v1/agents/me/wait.
"""
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import http_service
import owner_todos
import test_coordinator_blocking_wait as blocking
import test_wait_review_207r3 as r3
import waiting
import wake_log
from test_wait_review_207r2 import raw
from test_worker_hold_207 import WORKER

R3Case, actor_of = r3.R3Case, r3.actor_of


class R4M1ProjectionBudget(R3Case):
    """m1: a projection that spends the pass budget starts no observation."""

    def test_no_observation_starts_once_the_projection_spent_the_budget(self):
        since = self.worker_since()
        ops = []
        local = threading.local()
        mono, movement = time.monotonic, waiting.movement

        def directory(project_id):
            ops.append('dir')
            local.after_lookup = True
            return Path(self.tmp_path)

        def project(rows):
            projected = movement(rows)
            if getattr(local, 'after_lookup', False):
                ops.append('project')
                local.spent = 31
            return projected

        def observe(*args, **kwargs):
            ops.append('observe')
            return []
        with mock.patch.object(self.backend, 'wake_project_dir', directory), \
                mock.patch.object(waiting, 'movement', project), mock.patch.object(wake_log, 'observe', observe), \
                mock.patch.object(time, 'monotonic', lambda: mono() + getattr(local, 'spent', 0)):
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('fingerprint', body)
        self.assertEqual(['dir', 'project'], ops)
        self.assertTrue(self.free())


class R4M2OneNormalization(R3Case):
    """m2: the same canonical row read by the project converter and by the owner converter fingerprints alike."""

    BARE = {'task': 'own-one', 'title': 'own', 'status': 'open', 'claimable': False}

    def endpoint(self, row):
        endpoint = object.__new__(http_service.EndpointBackend)
        endpoint.actor_namespace = 'fixture'
        endpoint._run = lambda *args: {'items': [dict(row)], 'total': 1, 'next_offset': None}
        return endpoint

    def test_both_endpoint_converters_give_one_fingerprint_row(self):
        actor = actor_of(self)
        row = dict(self.BARE, owner=actor)
        endpoint = self.endpoint(row)
        page = endpoint._queue_item_from_row(self.project, row, [])
        owned = endpoint.agent_owner_rows(self.project, actor)['own']
        self.assertEqual(1, len(owned), owned)
        facts = ('task', 'review_state', 'pending_review_items', 'owner', 'status', 'contribution_id')
        project_row = waiting.normalize_item(dict(page, task=page['id']))
        owner_row = waiting.normalize_item(dict(owned[0], task=owned[0]['id']))
        self.assertEqual({name: project_row.get(name) for name in facts},
                         {name: owner_row.get(name) for name in facts})

    def check_unchanged_recovery(self, row):
        self.uncoordinate()
        endpoint = self.endpoint(row)
        with mock.patch.object(self.backend, 'agent_owner_rows', endpoint.agent_owner_rows, create=True):
            page = endpoint._queue_item_from_row(self.project, row, [])
            with self.snapshot([page]):
                baseline = self.worker()
            self.assertEqual(['own-one'], [item['task'] for item in baseline.data['items']])
            with self.snapshot([page], complete=False):
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + baseline.data['fingerprint'],
                                          self.agent)
        # Nothing changed: the partial read cannot establish a change, so it is unavailable, never a new cursor.
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertNotIn('fingerprint', body)
        self.assertTrue(self.free())

    def test_an_absent_count_through_both_converters_is_no_change(self):
        self.check_unchanged_recovery(dict(self.BARE, owner=actor_of(self), review_state='none'))

    def test_an_absent_review_state_through_both_converters_is_no_change(self):
        self.check_unchanged_recovery(dict(self.BARE, owner=actor_of(self), pending_review_items=0))


class R4M3OwnedRowDisagreement(R3Case):
    """m3: the page still shows an owned row the complete owner read omits; the reads share no snapshot."""

    def test_an_owned_row_missing_from_the_owner_read_is_unavailable(self):
        self.uncoordinate()
        own = self.row('known-own', assignee=actor_of(self), review_state='none')
        with self.snapshot([own]):
            baseline = self.worker()
        self.assertEqual(['known-own'], [item['task'] for item in baseline.data['items']])
        with self.snapshot([own], complete=False), self.owner_read():
            status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + baseline.data['fingerprint'],
                                      self.agent)
        self.assertEqual((503, '5'), (status, retry), body)
        self.assertFalse({'items', 'fingerprint', 'changed'} & body.keys(), body)
        self.assertTrue(self.free())

    def test_an_owned_row_both_reads_show_still_recovers(self):
        self.uncoordinate()
        actor = actor_of(self)
        own = self.row('known-own', assignee=actor, review_state='none')
        past = self.row('past-bound', assignee=actor, review_state='none')
        # A task someone else holds is in neither owner list; its absence there is no disagreement.
        theirs = self.row('theirs', review_state='none')
        with self.snapshot([own, theirs]):
            baseline = self.worker()
        with self.snapshot([own, theirs], complete=False), self.owner_read(own=[own, past]):
            answer = self.worker('timeout=1&since=' + baseline.data['fingerprint'])
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['known-own', 'past-bound'], sorted(item['task'] for item in answer.data['items']))


class R4S2Pins(R3Case):
    """s2: each plausible wrong fix the r3 suites accepted now fails an assertion."""

    def test_an_initially_empty_hold_keeps_its_elapsed_time_on_first_project_gain(self):
        self.unentitle()
        since = self.worker_since()
        finalize = http_service.ApiHandler._finalize_wait
        mono = time.monotonic
        local = threading.local()

        def gain(handler, ctx, status, body):
            answer = self.request('PATCH', '/v1/agents/' + self.agent_id, {'projects': [self.project]},
                                  token=self.tokens['cora'])
            self.assertEqual(200, answer.status, answer.data)
            local.offset = 7
            return finalize(handler, ctx, status, body)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', gain), \
                mock.patch.object(time, 'monotonic', lambda: mono() + getattr(local, 'offset', 0)):
            held = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, held.status, held.data)
        self.assertGreaterEqual(held.data['wait']['seconds'], 7, held.data['wait'])

    def test_a_late_decision_keeps_the_answered_completion(self):
        completions = []
        send = http_service.ApiHandler._send_wait

        def track(handler, ctx, status, response):
            if 'wait' in response:
                done = handler._wait_completion
                completions.append(None if done is None else (done[0], done[2] is response))
            return send(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_send_wait', track):
            r3.S1ClockAfterTheDecision.schedule(self, 10, decision=6)
        self.assertEqual([('answered', True)], completions)

    def test_a_late_decision_keeps_the_scope_it_read_with(self):
        """A project archived during the renewed decision that crosses the deadline: the answer is rebuilt."""
        other = self.create_project(self.admin, 'Q-Proj')
        self.assertEqual(200, self.member('cora', 'coordinator', project=other, token=self.admin).status)
        self.assertEqual(200, self.request('PATCH', '/v1/agents/' + self.agent_id,
                                           {'projects': [self.project, other]}, token=self.tokens['cora']).status)
        created = self.request('POST', '/v1/projects/%s/tasks' % other, {'title': 'q task'}, token=self.tokens['cora'])
        self.assertIn(created.status, (200, 201), created.data)
        task = created.data.get('id') or created.data.get('task', {}).get('id')
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (other, task), {},
                                           token=self.agent).status)
        since = self.worker_since()
        clock = blocking.ServerClock()
        real_monotonic = time.monotonic
        real_hold = http_service.ApiHandler._worker_hold
        real_pass = http_service.ApiHandler._worker_pass
        real_authority = self.service.agent_wait_authority
        starts, decisions = [], []

        def monotonic():
            return clock.now if getattr(clock.local, 'virtual', False) else real_monotonic()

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
                clock.advance(0.1)
                return result
            return real_pass(handler, *args, **kwargs)

        def sleep(handler, seconds):
            clock.charge(seconds)
            return True

        def authority(principal):
            if getattr(clock.local, 'virtual', False):
                decisions.append(clock.now)
                if len(decisions) == 1:
                    archived = self.request('POST', '/v1/projects/%s/archive' % other, {}, token=self.admin)
                    self.assertIn(archived.status, (200, 204), archived.data)
                clock.advance(6.0)
            return real_authority(principal)
        with mock.patch.object(time, 'monotonic', monotonic), \
                mock.patch.object(http_service.ApiHandler, '_worker_hold', hold), \
                mock.patch.object(http_service.ApiHandler, '_worker_pass', scan), \
                mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', sleep), \
                mock.patch.object(self.service, 'agent_wait_authority', authority), \
                mock.patch.object(http_service.ApiHandler, 'WAIT_INTERVAL', 5.0):
            answer = self.worker('timeout=10&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(1, len(starts), starts)
        self.assertNotIn(task, [item.get('task') for item in answer.data.get('items') or []])
        self.assertIs(True, answer.data.get('changed'))
        self.assertEqual((True, False), (answer.data['wait'].get('blocked'), answer.data['wait'].get('timed_out')))
        self.assertTrue(self.free())

    def test_a_busy_wait_place_at_rebuild_refuses_and_leaves_the_other_holder_its_place(self):
        key = self.credential()
        rebuild_reads = []
        real_tasks = http_service.ApiHandler._agent_project_tasks
        real_finalize = http_service.ApiHandler._finalize_wait
        final = threading.Event()

        def count(handler, project_id, many=False):
            if final.is_set():
                rebuild_reads.append(project_id)
            return real_tasks(handler, project_id, many)

        def occupy(handler, ctx, status, response):
            if not final.is_set():
                final.set()
                handler._wait_scope_at_read = ('changed',)
                self.assertTrue(self.slots.take(key, 20, 1, 'other-holder', None))
            return real_finalize(handler, ctx, status, response)
        since = self.worker_since()
        try:
            with mock.patch.object(http_service.ApiHandler, '_finalize_wait', occupy), \
                    mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', count):
                status, retry, body = raw(self.port, WORKER + '?timeout=1&since=' + since, self.agent)
            with self.slots._lock:
                held = (self.slots._total, dict(self.slots._by_key))
        finally:
            self.slots.release(key)
        self.assertEqual((503, '5', 'busy'), (status, retry, (body.get('error') or {}).get('code')), body)
        self.assertFalse({'items', 'fingerprint', 'wait'} & body.keys(), body)
        self.assertEqual([], rebuild_reads)
        self.assertEqual((1, {key: 1}), held)
        self.assertTrue(self.free())

    def test_a_positive_partial_read_answers_the_complete_reads_cursor_once(self):
        """A note and an owner reply of a second project the agent coordinates; the partial page is of the first,
        which it does not coordinate. The partial answer is the complete read's, folded once."""
        other = self.create_project(self.admin, 'Q-Proj')
        self.assertEqual(200, self.member('cora', 'coordinator', project=other, token=self.admin).status)
        self.assertEqual(200, self.request('PATCH', '/v1/agents/' + self.agent_id,
                                           {'projects': [self.project, other]}, token=self.tokens['cora']).status)
        self.assertEqual(200, self.grant(project=other, token=self.admin).status)
        self.uncoordinate()
        self.assertIn(other, self.service.agent_wait_authority(self.service.authenticate(self.agent))[1][5])
        old = self.worker_since()
        note = dict(r3.NOTE, to={'project': other})
        reply = {'id': 'reply_xy', 'project': other}
        complete_page = {'tasks': [], 'complete': True, 'queue': {}}

        def pages(first_complete):
            def read(handler, project_id, many=False):
                if project_id == self.project:
                    return {'tasks': [], 'complete': first_complete, 'queue': {}}
                return dict(complete_page)
            return mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', read)
        with self.notes([note]), mock.patch.object(owner_todos.OwnerTodos, 'read_replies',
                                                    lambda *args, **kwargs: [dict(reply)]):
            with pages(True):
                complete = self.worker('since=' + old)
            with pages(False), self.owner_read():
                partial = self.worker('timeout=1&since=' + old)
                retry = self.worker('timeout=1&since=' + complete.data['fingerprint'])
        self.assertEqual((200, 200, 503), (complete.status, partial.status, retry.status), partial.data)
        self.assertEqual([other], [item['project'] for item in complete.data['owner_replies']])
        for field in ('items', 'changed', 'fingerprint', 'coordinator_notes', 'owner_replies'):
            self.assertEqual(complete.data[field], partial.data[field], field)
        self.assertNotIn('fingerprint', retry.data)

    def test_an_entitled_hold_losing_its_last_project_returns_the_empty_answer_without_a_place(self):
        since = self.worker_since()
        real_finalize = http_service.ApiHandler._finalize_wait

        def lose(handler, ctx, status, response):
            self.unentitle()
            with mock.patch.object(http_service.ApiHandler, 'WAIT_GLOBAL_CAP', 0):
                return real_finalize(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', lose):
            answer = self.worker('timeout=1&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertFalse({'wait', 'claiming'} & answer.data.keys(), answer.data)
        self.assertEqual([], answer.data.get('items'))
        self.assertTrue(self.free())

    def test_a_rebuilt_coordinator_hold_keeps_its_whole_wait_block(self):
        since = self.baseline()['fingerprint']
        before = {}
        real_finalize = http_service.ApiHandler._finalize_wait

        def rebuild(handler, ctx, status, body):
            before.update(body['wait'])
            handler._wait_scope_at_read = ('changed',)
            return real_finalize(handler, ctx, status, body)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', rebuild):
            held = self.wait(query='&comments=others&timeout=1&since=' + since)
        self.assertEqual(200, held.status, held.data)
        self.assertEqual({'blocked', 'timed_out', 'seconds'}, set(before))
        self.assertEqual(before, held.data['wait'])


class R4S3OwnerRepliesInScope(R3Case):
    """s3: the owner replies a wait answers come from its own decision's note set N, the set final validation
    compares; main's live read (no cap) reached past it, where a lost role went unseen."""

    def coordinate_51(self):
        admin_uid = self.service.authenticate(self.admin).user_id
        projects = []
        for index in range(51):
            project = self.create_project(self.tokens['olive'], 'P%02d' % index)
            self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (project, admin_uid),
                                               {'role': 'coordinator'}, token=self.tokens['olive']).status)
            projects.append(project)
        projects.sort()
        created = self.request('POST', '/v1/agents', {'name': 'Super51', 'working_directory': '/home/x/super51',
                                                      'projects': projects}, token=self.admin)
        self.assertEqual(201, created.status, created.data)
        token, agent_id = created.data['credential']['secret'], created.data['agent']['id']
        for project in projects:
            self.assertEqual(200, self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (project, agent_id),
                                               {}, token=self.tokens['olive']).status)
        return admin_uid, projects, token

    def reply(self, project, steward, token, key):
        provisioned = self.request('PUT', '/v1/admin/owner-stewards',
                                   {'project_id': project, 'subject_id': self.ids['olive'], 'steward_id': steward,
                                    'enabled': True}, token=self.admin)
        self.assertEqual(200, provisioned.status, provisioned.data)
        added = self.request('POST', '/v1/projects/%s/owner-todos' % project,
                             {'subject_id': self.ids['olive'], 'horizon': 'now', 'title': key + ' todo',
                              'reason': key + ' check.', 'default_text': 'Keep.'}, token=token, key=key + '-add-0001')
        self.assertEqual(201, added.status, added.data)
        answered = self.request('POST', '/v1/projects/%s/owner-todos/%s/answer' % (project, added.data['id']),
                                {'expected_revision': added.data['revision'], 'answer': key + ' answer.'},
                                token=self.tokens['olive'], key=key + '-ans-0001')
        self.assertEqual(200, answered.status, answered.data)

    def test_a_reply_past_the_note_set_is_not_answered_and_a_demotion_inside_it_rebuilds(self):
        admin_uid, projects, token = self.coordinate_51()
        first, last = projects[0], projects[-1]
        self.reply(last, admin_uid, token, 'p51')
        principal = self.service.authenticate(token)
        notes = self.service.agent_wait_authority(principal)[1][5]
        self.assertNotIn(last, notes)
        # Past the note set the wait answers no reply: final validation could not see that role change.
        self.assertNotIn('owner_replies', self.worker('', token=token).data)
        self.reply(first, admin_uid, token, 'p01')
        before = self.worker('', token=token)
        self.assertEqual([first], [reply['project'] for reply in before.data.get('owner_replies') or []])
        real_finalize = http_service.ApiHandler._finalize_wait
        demoted = []

        def demote(handler, ctx, status, response):
            if not demoted:
                demoted.append(True)
                answer = self.request('PUT', '/v1/projects/%s/members/%s' % (first, admin_uid), {'role': 'viewer'},
                                      token=self.tokens['olive'])
                self.assertEqual(200, answer.status, answer.data)
            return real_finalize(handler, ctx, status, response)
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', demote):
            after = self.worker('', token=token)
        fresh = self.worker('', token=token)
        self.assertEqual(200, after.status, after.data)
        replied = [reply['project'] for reply in after.data.get('owner_replies') or []]
        self.assertNotIn(first, replied, 'the answer kept a reply its final authority no longer allows')
        # The demotion moved the 51st project into the note set: the rebuilt answer is the fresh read's.
        self.assertEqual([last], replied)
        self.assertEqual(fresh.data.get('owner_replies'), after.data.get('owner_replies'))


if __name__ == '__main__':
    unittest.main()
