"""kittrial-5bb.207 addendum 2 (VERIFIED with conditions 2026-12-07 21:00Z), step C2: the wait route's private use
observation, the accepted handoff and the fold. Service level, with the real Store on a temporary file.

- MUST-1 (v3 section 2; v4; v5; v6; B1, B2): a wait's observation stays PRIVATE until accepted; accepted entries are
  per-binding candidates per credential; the fold takes the greatest (moment, raw, seq) among the candidates still
  ELIGIBLE (record, binding, due); acknowledgement is by identity after a successful replace; agent presence never moves
  back; at the global cap the smallest candidate is evicted only among credentials holding two or more (B1).
- MUST-4: the post-reply offer never waits for the store lock; failures keep the entry; shutdown folds accepted entries.

Use stamps are made through authenticate(private_activity=True) and given chosen moments with ``_replace``, so the
order of moments is deterministic. Durable fields are read from the state file by a separate reader.
"""
import io
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

import http_auth
import test_coordinator_grant


def durable(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


class HandoffCase(test_coordinator_grant.Grants):
    def setUp(self):
        super().setUp()
        self.svc = self.service
        self.principal = self.svc.authenticate(self.agent, private_activity=True)
        self.credential_id = self.principal.credential_id
        self.binding = self.form_binding('worker')
        self.base_moment = self.svc._expiry_now()

    def form_binding(self, form, secret=None):
        """The binding a reply of ``form`` carries (v5/v6): the projects THAT form used, plus the note set."""
        return self.svc.wait_binding(self.svc.agent_wait_authority(self.private(secret))[1], form)

    def age(self, credential_id=None):
        with self.svc.store.lock:
            credential = self.svc.state['credentials'][credential_id or self.credential_id]
            credential['last_used'] = (credential.get('last_used') or self.svc._expiry_now()) - 600
            self.svc.store.save()

    def private(self, secret=None):
        return self.svc.authenticate(secret or self.agent, private_activity=True)

    def at(self, principal, moment, raw=None):
        """Give the principal's private observation a chosen moment (and raw time)."""
        stamp, seq = principal._private_activity
        principal._private_activity = (stamp._replace(moment=moment, raw=moment if raw is None else raw), seq)
        return principal

    def accept(self, principal, binding=None):
        return self.svc.accept_wait_activity(principal, self.binding if binding is None else binding)

    def fold(self):
        with self.svc.store.lock:
            self.svc._flush_activity(wait=0.0)

    def last_used(self, credential_id=None):
        return durable(self.svc.store.path)['credentials'][credential_id or self.credential_id].get('last_used')

    def candidates(self, credential_id=None):
        return list(self.svc._accepted_activity.get(('credential', credential_id or self.credential_id), []))


class PrivacyTests(HandoffCase):
    def test_a_private_observation_is_in_no_shared_index_and_no_save_folds_it(self):
        self.age()                                            # so a use would be DUE: a leak would be written
        before = self.last_used()
        self.private()
        self.assertNotIn(('credential', self.credential_id), self.svc._pending_activity)
        self.assertEqual(before, self.last_used())
        self.assertEqual(201, self.request('POST', '/v1/projects/%s/tasks' % self.project,
                                           {'title': 'unrelated'}, token=self.tokens['olive']).status)
        self.fold()
        self.assertEqual(before, self.last_used())

    def test_an_accepted_observation_is_written_by_the_next_fold(self):
        principal = self.at(self.private(), self.base_moment + 1000)
        self.assertTrue(self.accept(principal))
        self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())
        self.assertEqual([], self.candidates())


class CandidateTests(HandoffCase):
    def test_the_same_binding_coalesces_to_the_greater_moment(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        self.accept(self.at(self.private(), self.base_moment + 2000))
        self.accept(self.at(self.private(), self.base_moment + 1500))
        self.assertEqual([self.base_moment + 2000], [c.stamp.moment for c in self.candidates()])

    def second_project(self):
        """A second project Q where the agent's account may read but not coordinate (codexrev's P/Q case); the agent
        holds the coordinator grant on P."""
        made = self.request('POST', '/v1/projects', {'name': 'Queue'}, token=self.tokens['olive'])
        self.assertIn(made.status, (200, 201), made.data)
        q = made.data.get('id') or made.data.get('project', {}).get('id')
        self.assertEqual(200, self.member('cora', 'viewer', project=q).status)
        moved = self.request('PATCH', '/v1/agents/%s' % self.agent_id, {'projects': [self.project, q]},
                             token=self.tokens['cora'])
        self.assertEqual(200, moved.status, moved.data)
        self.assertEqual(200, self.grant().status)
        return q

    def two_forms(self):
        q = self.second_project()
        coordinator, worker = self.form_binding('coordinator'), self.form_binding('worker')
        self.assertNotEqual(coordinator, worker)                  # P only, against P and Q
        return q, coordinator, worker

    def archive(self, project):
        answer = self.request('POST', '/v1/projects/%s/archive' % project, {}, token=self.tokens['olive'])
        self.assertIn(answer.status, (200, 204), answer.data)

    def test_codexrevs_case_the_older_coordinator_reply_is_written_when_q_is_archived(self):
        for order in ('older first', 'newer first'):
            with self.subTest(order=order):
                self.setUp()
                q, coordinator, worker = self.two_forms()
                older = (self.at(self.private(), self.base_moment + 1000), coordinator)
                newer = (self.at(self.private(), self.base_moment + 2000), worker)
                for principal, binding in ((older, newer) if order == 'older first' else (newer, older)):
                    self.accept(principal, binding)
                self.assertEqual(2, len(self.candidates()))
                self.archive(q)
                self.fold()
                self.assertEqual(self.base_moment + 1000, self.last_used())
                self.assertEqual([], self.candidates())
                self.tearDown()

    def test_codexrevs_case_control_both_survive_and_the_newer_wins(self):
        _q, coordinator, worker = self.two_forms()
        self.accept(self.at(self.private(), self.base_moment + 1000), coordinator)
        self.accept(self.at(self.private(), self.base_moment + 2000), worker)
        self.fold()
        self.assertEqual(self.base_moment + 2000, self.last_used())

    def test_a_pending_ordinary_use_and_an_accepted_wait_the_greater_moment_wins_both_orders(self):
        for ordinary, waited in ((2000, 1000), (1000, 2000)):
            with self.subTest(ordinary=ordinary, waited=waited):
                self.setUp()
                record = self.svc.state['credentials'][self.credential_id]
                stamp = self.private()._private_activity[0]._replace(moment=self.base_moment + ordinary,
                                                                     raw=self.base_moment + ordinary)
                with self.svc.store.lock:
                    self.svc._observe_activity(stamp, record, True)
                self.accept(self.at(self.private(), self.base_moment + waited))
                self.fold()
                self.assertEqual(self.base_moment + 2000, self.last_used())
                self.tearDown()

    def test_a_not_due_newer_candidate_stays_and_the_durable_value_is_the_written_one(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        self.fold()
        self.accept(self.at(self.private(), self.base_moment + 1030))     # within the 60 s cadence: not due
        self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())        # B2: the DURABLE value
        self.assertEqual([self.base_moment + 1030], [c.stamp.moment for c in self.candidates()])


class CapTests(HandoffCase):
    def fake(self, key, moment, binding='b'):
        stamp = http_auth._Activity('credential', key, 'digest', 'user', None, None, moment, moment)
        return http_auth._Accepted(stamp, binding, moment)

    def fill(self, entries):
        with self.svc._accepted_lock:
            self.svc._accepted_activity.clear()
            for key, entry in entries:
                self.svc._accepted_activity.setdefault(('credential', key), []).append(entry)

    def test_with_a_credential_holding_two_the_smallest_of_those_goes_and_a_sole_older_one_stays(self):
        limit = self.svc.ACTIVITY_LIMIT
        entries = [('k%d' % i, self.fake('k%d' % i, 10 + i)) for i in range(limit - 1)]      # singles, the oldest 10
        entries += [('twin', self.fake('twin', 5000, 'x')), ('twin', self.fake('twin', 6000, 'y'))]
        self.fill(entries)
        with self.svc._accepted_lock:
            self.svc._evict_accepted_locked()
        self.assertEqual([6000], [c.stamp.moment for c in self.svc._accepted_activity[('credential', 'twin')]])
        self.assertIn(('credential', 'k0'), self.svc._accepted_activity)             # the sole, older one survives
        self.assertEqual(limit, sum(len(v) for v in self.svc._accepted_activity.values()))

    def test_with_only_sole_candidates_the_smallest_overall_goes_counted_and_logged_once(self):
        limit = self.svc.ACTIVITY_LIMIT
        self.fill([('k%d' % i, self.fake('k%d' % i, 10 + i)) for i in range(limit + 1)])
        err = io.StringIO()
        with mock.patch('sys.stderr', err), self.svc._accepted_lock:
            self.svc._evict_accepted_locked()
        self.assertNotIn(('credential', 'k0'), self.svc._accepted_activity)
        self.assertEqual(limit, sum(len(v) for v in self.svc._accepted_activity.values()))
        self.assertEqual(1, self.svc.activity_counters['evicted'])
        self.assertEqual(1, err.getvalue().count('dropped at the cap'))
        self.assertNotIn('k0', err.getvalue())                         # no key or token in the line


class SaveRaceTests(HandoffCase):
    def test_an_entry_arriving_during_the_save_survives_its_success(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        late = self.at(self.private(), self.base_moment + 2000)
        real_write = self.svc.store._write

        def write():
            self.accept(late)                                              # B arrives after A is staged
            return real_write()
        with mock.patch.object(self.svc.store, '_write', write):
            self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())
        self.assertEqual([self.base_moment + 2000], [c.stamp.moment for c in self.candidates()])
        self.fold()
        self.assertEqual(self.base_moment + 2000, self.last_used())

    def test_a_failed_save_leaves_only_the_newer_entry_and_disk_unchanged(self):
        before = self.last_used()
        self.accept(self.at(self.private(), self.base_moment + 1000))
        late = self.at(self.private(), self.base_moment + 2000)

        def write():
            self.accept(late)
            raise OSError('disk full')
        err = io.StringIO()
        with mock.patch.object(self.svc.store, '_write', write), mock.patch('sys.stderr', err):
            self.fold()
        self.assertEqual(before, http_auth.Store(self.svc.store.path).state['credentials'][self.credential_id]
                         .get('last_used'))                               # a separate reader
        self.assertEqual([self.base_moment + 2000], [c.stamp.moment for c in self.candidates()])
        self.assertEqual(1, self.svc.activity_counters['failed'])
        self.assertIn('activity save failed', err.getvalue())
        self.fold()
        self.assertEqual(self.base_moment + 2000, self.last_used())


class OfferTests(HandoffCase):
    def test_the_offer_never_waits_for_a_held_lock(self):
        self.accept(self.at(self.private(), self.base_moment + 1000))
        held, release = threading.Event(), threading.Event()

        def competitor():
            with self.svc.store.lock:
                held.set()
                release.wait(10)
        thread = threading.Thread(target=competitor)
        thread.start()
        try:
            self.assertTrue(held.wait(10))
            err = io.StringIO()
            answers = []
            offering = threading.Thread(target=lambda: answers.append(self.svc.offer_activity()))
            with mock.patch('sys.stderr', err):
                offering.start()
                offering.join(2)                             # the competitor still holds the lock throughout
                self.assertFalse(offering.is_alive(), 'the offer waited for the lock')
            self.assertEqual([False], answers)
            self.assertEqual(1, self.svc.activity_counters['skipped_busy'])
            self.assertIn('kept for the next save', err.getvalue())
        finally:
            release.set()
            thread.join(10)
        self.assertEqual(1, len(self.candidates()))
        self.assertTrue(self.svc.offer_activity())
        self.assertEqual(self.base_moment + 1000, self.last_used())

    def test_a_graceful_stop_writes_an_accepted_only_entry(self):
        with self.svc.store.lock:                            # accepted-only: drop the fixture's own pending uses
            self.svc._pending_activity.clear()                # (its sign-in sessions, not yet due)
            self.svc._agent_activity.clear()
        self.accept(self.at(self.private(), self.base_moment + 1000))
        self.assertNotIn(('credential', self.credential_id), self.svc._pending_activity)    # accepted-only
        self.svc.stop_activity()
        self.assertEqual(self.base_moment + 1000, self.last_used())
        self.assertFalse(self.accept(self.at(self.private(), self.base_moment + 2000)))    # admission closed


class PresenceTests(HandoffCase):
    def test_presence_never_moves_back_on_an_ordinary_only_fold(self):
        later = self.svc._raw_now() + 1000
        self.accept(self.at(self.private(), self.base_moment + 1000, raw=later))
        self.fold()
        seen = durable(self.svc.store.path)['agents'][self.agent_id]['last_seen_at']
        self.assertEqual(http_auth.now_iso(later), seen)
        # an ordinary use of the same agent after a backward step of the wall clock
        record = self.svc.state['credentials'][self.credential_id]
        stamp = self.private()._private_activity[0]._replace(moment=self.base_moment + 3000, raw=later - 500)
        with self.svc.store.lock:
            self.svc._observe_activity(stamp, record, True)
        self.fold()
        self.assertEqual(seen, durable(self.svc.store.path)['agents'][self.agent_id]['last_seen_at'])
        self.assertEqual(self.base_moment + 3000, self.last_used())         # its own last_used still moves


for name in unittest.defaultTestLoader.getTestCaseNames(test_coordinator_grant.Grants):
    for case in (HandoffCase, PrivacyTests, CandidateTests, CapTests, SaveRaceTests, OfferTests, PresenceTests):
        if name not in vars(case) and name.startswith('test_'):
            setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
