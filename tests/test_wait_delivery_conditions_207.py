"""kittrial-5bb.207 delivery conditions (VERIFIED with conditions 2026-12-07 21:00Z) not pinned under their own names by
the C1-C3 modules: T1g (v4/v5), T4a and T4c (v4 MUST-4 b, c).

- T1g: credentials X and Y of ONE agent complete in reverse order across separate saves, in both orders. Each
  credential's last_used is its own newest; agents[a].last_seen_at is the newest valid use and an older completion
  arriving later never lowers it.
- T4a: on a keep-alive connection, a competitor takes store.lock once the wait reply is final-validated and holds it
  until the NEXT request on that connection has been entered (the dispatch-start hook). The offer reports skipped_busy;
  no wall-clock threshold.
- T4c: one injected save failure, then an UNRELATED save (a POST by another principal) with no new use by this
  identity in between: the durable last_used is the ORIGINAL stamp's moment, and the failure line names no key.
"""
import http.client
import io
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

import http_auth
import http_service
import test_coordinator_grant
import test_wait_activity_handoff_207 as handoff


class T1gTwoCredentialsOfOneAgent(handoff.HandoffCase):
    def second_credential(self):
        made = self.request('POST', '/v1/agents/%s/credentials' % self.agent_id, {}, token=self.tokens['cora'])
        self.assertIn(made.status, (200, 201), made.data)
        secret = made.data.get('secret') or made.data.get('credential', {}).get('secret')
        self.assertTrue(secret, made.data)
        return secret

    def seen(self):
        return handoff.durable(self.svc.store.path)['agents'][self.agent_id].get('last_seen_at')

    def test_reverse_completion_across_saves_in_both_orders(self):
        for order in ('newer first', 'older first'):
            with self.subTest(order=order):
                self.setUp()
                y_secret = self.second_credential()
                x = self.private()
                y = self.private(y_secret)
                y_id = y.credential_id
                self.age(y_id)
                raw = self.svc._raw_now()
                older = (self.at(x, self.base_moment + 1000, raw=raw + 1000), self.binding, x.credential_id)
                newer = (self.at(y, self.base_moment + 2000, raw=raw + 2000), self.form_binding('worker', y_secret),
                         y_id)
                for principal, binding, _id in ((newer, older) if order == 'newer first' else (older, newer)):
                    self.assertTrue(self.accept(principal, binding))
                    self.fold()                                      # each completion in its own save
                self.assertEqual(self.base_moment + 1000, self.last_used(x.credential_id))
                self.assertEqual(self.base_moment + 2000, self.last_used(y_id))
                self.assertEqual(http_auth.now_iso(raw + 2000), self.seen())
                # The store reopened: the same durable values.
                reopened = http_auth.Store(self.svc.store.path).state
                self.assertEqual(http_auth.now_iso(raw + 2000), reopened['agents'][self.agent_id]['last_seen_at'])
                self.tearDown()


class T4cFailureThenUnrelatedSave(handoff.HandoffCase):
    def test_the_original_moment_is_written_by_an_unrelated_save(self):
        self.age()
        self.assertTrue(self.accept(self.at(self.private(), self.base_moment + 1000)))
        real_write = self.svc.store._write
        calls = []

        def fail_once():
            calls.append(1)
            if len(calls) == 1:
                raise OSError('disk full')
            return real_write()
        err = io.StringIO()
        with mock.patch.object(self.svc.store, '_write', fail_once), mock.patch('sys.stderr', err):
            self.fold()
            self.assertEqual(1, self.svc.activity_counters['failed'])
            # An UNRELATED save: another principal's write; no new use by this identity in between.
            made = self.request('POST', '/v1/projects/%s/tasks' % self.project, {'title': 'unrelated'},
                                token=self.tokens['olive'])
            self.assertEqual(201, made.status, made.data)
        self.assertEqual(self.base_moment + 1000, self.last_used())
        self.assertEqual([], self.candidates())
        log = err.getvalue()
        self.assertEqual(1, log.count('activity save failed'))
        self.assertNotIn(self.credential_id, log)
        self.assertNotIn(self.agent, log)


class T4bCrossProcessLockIsBusyNotFailed(handoff.HandoffCase):
    """v4 MUST-4 b's table: a try-lock that fails is the BUSY class (kept, counter skipped_busy), never a transient
    save failure. Another process holding <state>.lock is that case; base pinned it silent (test_http_project_create
    HeldLockTests), so nothing is printed and the entry is written by the next save."""

    def test_another_process_holding_the_state_lock_is_busy_and_silent(self):
        self.age()
        self.assertTrue(self.accept(self.at(self.private(), self.base_moment + 1000)))
        before = self.last_used()
        real_lock = http_auth.file_lock
        lock_path = str(self.svc.store.path) + '.lock'

        def held(path, timeout=60.0, *args, **kwargs):
            if str(path) == lock_path:
                raise TimeoutError('Timed out waiting for lock %s' % path)
            return real_lock(path, timeout, *args, **kwargs)
        err = io.StringIO()
        with mock.patch.object(http_auth, 'file_lock', held), mock.patch('sys.stderr', err):
            self.fold()
        self.assertEqual('', err.getvalue())
        self.assertEqual((0, 1), (self.svc.activity_counters['failed'], self.svc.activity_counters['skipped_busy']))
        self.assertEqual(before, self.last_used())
        self.assertEqual([self.base_moment + 1000], [c.stamp.moment for c in self.candidates()])
        self.fold()
        self.assertEqual(self.base_moment + 1000, self.last_used())

    def test_a_replace_timeout_is_still_a_transient_failure(self):
        self.age()
        self.assertTrue(self.accept(self.at(self.private(), self.base_moment + 1000)))

        def refused():
            raise TimeoutError('The service state file stayed open in a reader; it was not replaced')
        err = io.StringIO()
        with mock.patch.object(self.svc.store, '_write', refused), mock.patch('sys.stderr', err):
            self.fold()
        self.assertEqual((1, 0), (self.svc.activity_counters['failed'], self.svc.activity_counters['skipped_busy']))
        self.assertIn('activity save failed (TimeoutError)', err.getvalue())
        self.assertEqual([self.base_moment + 1000], [c.stamp.moment for c in self.candidates()])


class T4aKeepAliveOfferNeverWaits(test_coordinator_grant.Grants):
    def test_the_next_request_on_the_connection_is_entered_while_the_lock_is_still_held(self):
        service = self.service
        credential_id = service.authenticate(self.agent).credential_id
        with service.store.lock:
            credential = service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or service._expiry_now()) - 600
            service.store.save()
        validated, held, entered, done = (threading.Event() for _ in range(4))
        state = {'armed': False, 'held_at_entry': None}

        def competitor():
            if not validated.wait(10):
                return
            with service.store.lock:
                held.set()
                entered.wait(10)
                state['held_at_entry'] = entered.is_set()
            done.set()
        thread = threading.Thread(target=competitor, daemon=True)
        thread.start()
        real_send_wait = http_service.ApiHandler._send_wait
        real_served = http_service.ApiHandler._dispatch_served

        def send_wait(handler, ctx, status, response):
            validated.set()                         # the reply is final-validated: the competitor takes the lock
            held.wait(10)
            return real_send_wait(handler, ctx, status, response)

        def served(handler, method):
            if state['armed'] and held.is_set() and not done.is_set():
                entered.set()                       # dispatch start of the NEXT request, before it needs the lock
                done.wait(10)
            return real_served(handler, method)
        before = service.activity_counters['skipped_busy']
        with mock.patch.object(http_service.ApiHandler, '_send_wait', send_wait), \
                mock.patch.object(http_service.ApiHandler, '_dispatch_served', served):
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
            try:
                connection.request('GET', '/v1/agents/me/wait', headers={'Authorization': 'Bearer ' + self.agent})
                first = connection.getresponse()
                first.read()
                state['armed'] = True
                connection.request('GET', '/v1/agents/me/next', headers={'Authorization': 'Bearer ' + self.agent})
                second = connection.getresponse()
                second.read()
            finally:
                connection.close()
        thread.join(10)
        self.assertEqual(200, first.status)
        self.assertEqual(200, second.status)
        self.assertIs(True, state['held_at_entry'], 'the next request was not entered while the lock was held')
        self.assertEqual(before + 1, service.activity_counters['skipped_busy'])
        stored = json.loads(Path(service.store.path).read_text(encoding='utf-8'))
        self.assertIsNotNone(stored['credentials'][credential_id].get('last_used'))


for name in unittest.defaultTestLoader.getTestCaseNames(test_coordinator_grant.Grants):
    for case in (T1gTwoCredentialsOfOneAgent, T4cFailureThenUnrelatedSave, T4aKeepAliveOfferNeverWaits):
        if name not in vars(case) and name.startswith('test_'):
            setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
