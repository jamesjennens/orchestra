"""kittrial-5bb.207 addendum 2 (VERIFIED with conditions, 2026-12-07 21:00Z), step C1: the read-only decision phase.

Section 1 of addendum 2 and phase table P0-P3 of amendment v3 (section 6): a wait pass reads its expiry clock ONCE,
OUTSIDE the store lock (P0), and its decision (P1, agent_wait_authority) then holds the lock for reads only: no clock
commit, no save, no reconcile, no audit append. The final validation (P3) opens a fresh pass clock for each attempt
and primes it outside the lock the same way.

Instrumented with the REAL methods (no _expiry_now mock): a per-thread depth recorder on the store lock, and recorders
on RecordStore.monotonic_now, Store.save and Service.audit that note the executing thread's lock depth at each call.
"""
import threading
import unittest
from types import SimpleNamespace

import http_auth


class DepthLock:
    """An RLock that knows, per thread, how deep its owner holds it."""

    def __init__(self):
        self._lock = threading.RLock()
        self._local = threading.local()

    def depth(self):
        return getattr(self._local, 'depth', 0)

    def acquire(self, *args, **kwargs):
        taken = self._lock.acquire(*args, **kwargs)
        if taken:
            self._local.depth = self.depth() + 1
        return taken

    def release(self):
        self._local.depth = self.depth() - 1
        self._lock.release()

    __enter__ = acquire

    def __exit__(self, *_exc):
        self.release()


class DecisionPhaseTests(unittest.TestCase):
    def setUp(self):
        self.calls = []                      # (what, lock depth of the calling thread)
        self.monotone = 100
        self.raw = 80
        self.agent = {'id': 'agent', 'enabled': True, 'role': 'worker', 'projects': ['first', 'second']}
        self.credential = {'agent_id': 'agent', 'user_id': 'worker', 'revoked': False, 'project_id': None,
                           'actor': 'agent', 'scopes': ['tasks'], 'expires_at': 1e12, 'agent_raw_expires_at': 1e12}
        self.state = {'agents': {'agent': self.agent}, 'credentials': {'key': self.credential},
                      'users': {'worker': {'id': 'worker', 'disabled': False},
                                'owner': {'id': 'owner', 'disabled': False}},
                      'projects': {'first': {}, 'second': {}},
                      'memberships': {'first': {'worker': 'coordinator', 'owner': 'owner'},
                                      'second': {'worker': 'viewer'}},
                      'coordinator_grants': {'first': {'agent': {'granted_by': 'owner'}}}}
        self.lock = DepthLock()

        def clock():
            self.calls.append(('clock', self.lock.depth()))
            return self.monotone

        def save(*_args, **_kwargs):
            self.calls.append(('save', self.lock.depth()))
        self.service = http_auth.Service(SimpleNamespace(
            state=self.state, lock=self.lock, now=lambda: self.raw, save=save, save_soon=save,
            refresh_authority=lambda **_kwargs: None, records=SimpleNamespace(monotonic_now=clock)))
        real_audit = self.service.audit

        def audit(*args, **kwargs):
            self.calls.append(('audit', self.lock.depth()))
            return real_audit(*args, **kwargs)
        self.service.audit = audit
        self.principal = http_auth.Principal('worker', 'Worker', False, 'credential', 'agent',
                                             credential_id='key', agent_id='agent')

    def fresh_pass(self):
        self.calls.clear()
        self.service.begin_request_clock()
        try:
            return self.service.agent_wait_authority(self.principal)
        finally:
            self.service.end_request_clock()

    def test_a_fresh_pass_reads_the_clock_once_outside_the_lock(self):
        self.fresh_pass()
        self.assertEqual([('clock', 0)], [call for call in self.calls if call[0] == 'clock'])

    def test_the_decision_holds_the_lock_for_reads_only(self):
        self.fresh_pass()
        self.assertEqual([], [call for call in self.calls if call[0] in ('save', 'audit')])

    def test_each_later_pass_reads_its_own_clock_outside_the_lock(self):
        for moment in (100, 150, 200):
            with self.subTest(moment=moment):
                self.monotone = moment
                self.fresh_pass()
                self.assertEqual([('clock', 0)], [call for call in self.calls if call[0] == 'clock'])

    def test_a_refusal_in_the_phase_writes_nothing_either(self):
        self.credential['revoked'] = True
        self.calls.clear()
        self.service.begin_request_clock()
        try:
            with self.assertRaises(http_auth.HttpError):
                self.service.agent_wait_authority(self.principal)
        finally:
            self.service.end_request_clock()
        self.assertEqual([('clock', 0)], [call for call in self.calls if call[0] == 'clock'])
        self.assertEqual([], [call for call in self.calls if call[0] in ('save', 'audit')])


if __name__ == '__main__':
    unittest.main()
