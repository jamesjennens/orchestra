"""kittrial-5bb.207 addendum 2 (VERIFIED with conditions), step C2 (HTTP): ONE completion decision on both send branches.

v3 section 4, v4 MUST-3, and the delivery conditions T3b and Q1: a wait's private observation is accepted ONLY for an
'answered' outcome whose exact body was sent with status 200, bound to the scope that authorized it. Capacity busy (200,
Retry-After 5), exhausted scope churn (503), a refusal and an unentitled worker's empty 200 never hand off. Real HTTP.
"""
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

import http_service
import test_coordinator_grant


class CompletionTests(test_coordinator_grant.Grants):
    def setUp(self):
        super().setUp()
        self.credential_id = self.service.authenticate(self.agent).credential_id
        # The fixture's own authentication wrote this credential's first use; age it past the 60 s cadence, so a
        # wait's accepted use is DUE and a handed-off stamp is visible on disk.
        with self.service.store.lock:
            credential = self.service.state['credentials'][self.credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()
        # The post-reply offer runs AFTER the reply is sent (by design): a test waits for it on a bounded event.
        self.offered = threading.Event()
        real_offer = self.service.offer_activity

        def offer():
            try:
                return real_offer()
            finally:
                self.offered.set()
        self.service.offer_activity = offer

    def age(self):
        with self.service.store.lock:
            credential = self.service.state['credentials'][self.credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()

    def last_used(self):
        stored = json.loads(Path(self.service.store.path).read_text(encoding='utf-8'))
        return stored['credentials'][self.credential_id].get('last_used')

    def accepted(self):
        return self.service._accepted_activity.get(('credential', self.credential_id), [])

    def baseline(self):
        answer = self.request('GET', '/v1/agents/me/wait?form=coordinator&comments=others', token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        return answer.data['fingerprint']

    def test_an_answered_coordinator_wait_hands_off_and_is_written(self):
        self.assertEqual(200, self.grant().status)
        before = self.last_used()
        self.assertEqual(200, self.request('GET', '/v1/agents/me/wait?form=coordinator', token=self.agent).status)
        self.assertTrue(self.offered.wait(10))
        self.assertNotEqual(before, self.last_used())
        self.assertEqual([], self.accepted())

    def test_an_answered_worker_wait_hands_off(self):
        before = self.last_used()
        self.assertEqual(200, self.request('GET', '/v1/agents/me/wait', token=self.agent).status)
        self.assertTrue(self.offered.wait(10))
        self.assertNotEqual(before, self.last_used())

    def test_capacity_busy_never_hands_off_and_keeps_its_header(self):
        self.assertEqual(200, self.grant().status)
        since = self.baseline()
        self.assertTrue(self.offered.wait(10))           # the baseline is an answered wait: its own offer
        self.age()                                       # the baseline's own use was written: age it again
        self.offered.clear()
        before = self.last_used()
        with mock.patch.object(http_service.ApiHandler, '_take_wait_slot', lambda _self, _key: False):
            answer = self.request('GET', '/v1/agents/me/wait?form=coordinator&comments=others&timeout=5&since='
                                  + since, token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual({'blocked': False, 'reason': 'busy'}, answer.data['wait'])
        self.assertEqual('5', answer.headers.get('retry-after'))
        self.assertFalse(self.offered.wait(1))                   # no handoff, so no offer
        self.service.store.save()
        self.assertEqual(before, self.last_used())
        self.assertEqual([], self.accepted())

    def test_a_refused_wait_never_hands_off(self):
        before = self.last_used()                                     # no coordinator grant: a held coordinator wait
        answer = self.request('GET', '/v1/agents/me/wait?form=coordinator&timeout=5&since=' + 'f' * 64,
                              token=self.agent)
        self.assertIn(answer.status, (400, 403), answer.data)
        self.assertFalse(self.offered.wait(1))                   # no handoff, so no offer
        self.service.store.save()
        self.assertEqual(before, self.last_used())
        self.assertEqual([], self.accepted())

    def test_exhausted_scope_churn_is_a_503_and_never_hands_off(self):
        before = self.last_used()
        real = self.service.agent_wait_authority
        turn = {'n': 0}

        def churning(principal):
            agent, scope = real(principal)
            turn['n'] += 1
            return agent, scope + (turn['n'],)                      # a different scope at every call
        with mock.patch.object(self.service, 'agent_wait_authority', churning):
            answer = self.request('GET', '/v1/agents/me/wait', token=self.agent)
        self.assertEqual(503, answer.status, answer.data)
        self.assertFalse(self.offered.wait(1))                   # no handoff, so no offer
        self.service.store.save()
        self.assertEqual(before, self.last_used())
        self.assertEqual([], self.accepted())

    def test_a_worker_with_no_entitled_project_gets_the_empty_200_and_no_stamp(self):
        moved = self.request('PATCH', '/v1/agents/%s' % self.agent_id, {'projects': []}, token=self.tokens['cora'])
        self.assertEqual(200, moved.status, moved.data)
        before = self.last_used()
        answer = self.request('GET', '/v1/agents/me/wait', token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([], answer.data['items'])
        self.assertFalse(self.offered.wait(1))                   # no handoff, so no offer
        self.service.store.save()
        self.assertEqual(before, self.last_used())
        self.assertEqual([], self.accepted())


for name in unittest.defaultTestLoader.getTestCaseNames(test_coordinator_grant.Grants):
    if name not in vars(CompletionTests) and name.startswith('test_'):
        setattr(CompletionTests, name, None)

if __name__ == '__main__':
    unittest.main()
