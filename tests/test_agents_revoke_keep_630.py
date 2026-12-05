"""kittrial-5bb.630 r2 (codexrev M4): "never revoke the newest working key of a scope set", checked by the SERVER.

r1 checked it only in the browser, before the confirmation dialog: if the newer key stopped working while the dialog
was open, the confirmed batch still revoked the last working one. The superseded-key revoke now names the key it
keeps, `{"keep": "<credential id>"}`, and the server verifies it under the store lock before revoking: the kept key is
this agent's, not this key, not revoked, working now, of the same scope set and newer. Otherwise 409 and nothing
changes (no revocation, no audit event). A manual revoke without `keep` is unchanged.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unittest import mock  # noqa: E402

import test_http_agents as agents  # noqa: E402
from test_agent_credential_lifetime import Service90  # noqa: E402


class RevokeKeep(agents.AgentHarness):
    def setUp(self):
        with mock.patch.object(agents, 'Service', Service90):
            super().setUp()
        self.tick = [self.store.now()]
        self.store.clock = lambda: self.tick[0]
        admin = self.admin_token()
        self.create_account(admin, 'alice', 'synthetic-password-1')
        self.create_account(admin, 'bob', 'synthetic-password-2')
        self.alice = self.login('alice', 'synthetic-password-1')[0]
        self.bob = self.login('bob', 'synthetic-password-2')[0]
        self.agent, _, made = self.agent_secret(self.alice, name='Alice agent', scopes=['read'])
        self.old = made['credential']['id']
        self.tick[0] += 5                                   # created_at has one-second resolution
        self.new = self.issue(self.alice, self.agent, ['read'])
        self.tick[0] += 5
        self.other_scopes = self.issue(self.alice, self.agent, ['tasks'])
        self.b_agent, _, made = self.agent_secret(self.bob, name='Bob agent', scopes=['read'])
        self.b_key = made['credential']['id']

    def issue(self, token, agent, scopes):
        made = self.request('POST', '/v1/agents/%s/credentials' % agent, {'label': 'k', 'scopes': scopes}, token=token)
        self.assertEqual(201, made.status, made.data)
        return made.data['credential']['id']

    def revoke(self, credential, body, key):
        return self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (self.agent, credential), body,
                            token=self.alice, key='revoke-keep-' + key)

    def revoked(self, credential):
        return bool(self.service.state['credentials'][credential]['revoked'])

    def audits(self, credential):
        return [e for e in self.service.state['audit'] if e.get('action') == 'agents.credentials.revoked'
                and e.get('outcome') == 'committed' and e.get('target_credential_id') == credential]

    def rejected(self, credential):
        # The route's refusal record names the route action and the reason, not the target credential.
        return [e for e in self.service.state['audit'] if e.get('outcome') == 'rejected'
                and e.get('action') == 'agents.credentials.revoke' and e.get('reason') == 'conflict']

    def refused(self, keep, key):
        before = len(self.rejected(self.old))
        answer = self.revoke(self.old, {'keep': keep}, key)
        self.assertEqual(409, answer.status, answer.data)
        self.assertFalse(self.revoked(self.old))
        self.assertEqual([], self.audits(self.old))
        # docs/HTTP_DEPLOYMENT.md (r3): the refused request is recorded once, as a rejected route audit record.
        self.assertEqual(before + 1, len(self.rejected(self.old)), self.service.state['audit'][-3:])

    def test_the_newer_working_key_of_the_same_scopes_is_kept_and_the_old_one_revoked(self):
        self.assertIn(self.revoke(self.old, {'keep': self.new}, 'k-ok').status, (200, 204))
        self.assertTrue(self.revoked(self.old))
        self.assertFalse(self.revoked(self.new))
        self.assertEqual(1, len(self.audits(self.old)))

    def test_the_race_the_kept_key_was_revoked_meanwhile(self):
        # The page read k_new as the newest working key; it was revoked before the batch's request arrived.
        self.assertIn(self.revoke(self.new, {}, 'k-elsewhere').status, (200, 204))
        self.refused(self.new, 'k-race')

    def test_the_kept_key_stopped_working(self):
        with self.service.store.lock:
            self.service.state['credentials'][self.new]['expires_at'] = self.tick[0] - 1
            self.service.state['credentials'][self.new]['agent_raw_expires_at'] = self.tick[0] - 1
        self.refused(self.new, 'k-expired')

    def test_a_kept_key_of_other_scopes_an_older_one_itself_or_another_agents_is_refused(self):
        for n, keep in enumerate((self.other_scopes, self.old, self.b_key, 'cred_does_not_exist')):
            with self.subTest(keep=keep):
                self.refused(keep, 'k-bad-%d' % n)
        # The older key cannot keep the newer one either.
        answer = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (self.agent, self.new), {'keep': self.old},
                              token=self.alice, key='revoke-keep-k-older')
        self.assertEqual(409, answer.status, answer.data)
        self.assertFalse(self.revoked(self.new))

    def test_a_manual_revoke_without_keep_is_unchanged(self):
        self.assertIn(self.revoke(self.new, {}, 'k-manual').status, (200, 204))
        self.assertTrue(self.revoked(self.new))

    def test_an_unknown_field_or_a_keep_that_is_not_an_id_is_refused(self):
        for n, body in enumerate(({'keep': self.new, 'force': True}, {'keep': 7}, {'keep': ['x']})):
            with self.subTest(body=body):
                answer = self.revoke(self.old, body, 'k-shape-%d' % n)
                self.assertIn(answer.status, (400, 422), answer.data)
                self.assertFalse(self.revoked(self.old))


    # -- r3 (RC 01a23c..., codexrev M1/M2, Neon N1) -------------------------------------------------------------------
    def test_an_explicit_null_or_empty_keep_is_refused_not_a_manual_revoke(self):
        # codexrev M1: a SUPPLIED keep must be a credential id; only an ABSENT keep means a manual revoke.
        for n, body in enumerate(({'keep': None}, {'keep': ''})):
            with self.subTest(body=body):
                answer = self.revoke(self.old, body, 'k-null-%d' % n)
                self.assertIn(answer.status, (400, 422), answer.data)
                self.assertFalse(self.revoked(self.old))
                self.assertEqual([], self.audits(self.old))

    def test_a_guarded_revoke_of_an_already_revoked_key_still_checks_keep(self):
        # codexrev M2: the no-op success for an already revoked target must not skip the keep check.
        self.assertIn(self.revoke(self.old, {}, 'k-first').status, (200, 204))          # revoked manually
        self.assertIn(self.revoke(self.new, {}, 'k-new-gone').status, (200, 204))       # the newer one too
        refused = self.revoke(self.old, {'keep': self.new}, 'k-guarded-after')
        self.assertEqual(409, refused.status, refused.data)
        # With a valid keep the no-op success stands, and a manual retry of a revoked key is unchanged.
        third = self.issue(self.alice, self.agent, ['read'])
        self.assertIn(self.revoke(self.old, {'keep': third}, 'k-guarded-ok').status, (200, 204))
        self.assertIn(self.revoke(self.old, {}, 'k-manual-again').status, (200, 204))
        self.assertEqual(1, len(self.audits(self.old)))

    def test_the_keep_check_runs_under_the_store_lock(self):
        # Neon N1: the kept key is revoked while the guarded request waits for the store lock; the check, made under
        # the lock, sees it and refuses.
        import threading
        box = {}
        with self.service.store.lock:
            worker = threading.Thread(target=lambda: box.setdefault('answer', self.revoke(self.old, {'keep': self.new}, 'k-locked')))
            worker.start()
            worker.join(1.0)
            self.assertTrue(worker.is_alive(), 'the guarded request should be waiting for the store lock')
            self.service.state['credentials'][self.new]['revoked'] = True
        worker.join(60)
        self.assertEqual(409, box['answer'].status, box['answer'].data)
        self.assertFalse(self.revoked(self.old))

    # -- kittrial-5bb.660: the .630 r3 review notes ------------------------------------------------------------------
    def test_the_store_lock_is_held_at_the_keep_check_itself(self):
        # codexrev SHOULD, Neon SHOULD-1: the shipped lock pin blocks the request at its FIRST lock and so misses a
        # lock dropped around the keep check. This probe is at the check: while it runs, another thread must not be
        # able to take the store lock.
        import threading
        real = type(self.service)._require_kept_credential
        probes = []

        def probe(service, *args, **kwargs):
            box = {}

            def try_lock():
                # The other thread releases what it took itself (an RLock is released only by its owner).
                took = service.store.lock.acquire(timeout=0.5)
                if took:
                    service.store.lock.release()
                box['took'] = took
            other = threading.Thread(target=try_lock)
            other.start()
            other.join(5)
            probes.append(box.get('took'))
            return real(service, *args, **kwargs)
        from unittest import mock
        with mock.patch.object(type(self.service), '_require_kept_credential', autospec=True, side_effect=probe):
            answer = self.revoke(self.old, {'keep': self.new}, 'k-660-lock')
        self.assertIn(answer.status, (200, 204), answer.data)
        self.assertEqual([False], probes, 'the store lock was free during the keep check')

    def raw_revoke(self, credential, text, key):
        import http.client
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            client.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (self.agent, credential), body=text,
                           headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.alice,
                                    'Idempotency-Key': 'revoke-keep-' + key})
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    def all_rejected(self):
        return [e for e in self.service.state['audit'] if e.get('outcome') == 'rejected'
                and e.get('action') == 'agents.credentials.revoke']

    def test_a_keep_named_twice_is_refused(self):
        # codexrev SHOULD, Neon NOTE-1: with keep named twice the last one won. It is refused (422): nothing revoked,
        # no revoked event, and exactly one rejected route record (r2, codexrev 1; r1 compared with a null keep, which
        # writes none, and so could not see that the duplicate wrote none either).
        for n, text in enumerate(('{"keep": "%s", "keep": "%s"}' % (self.old, self.new),
                                  '{"keep": "%s", "keep": "%s"}' % (self.new, self.new))):
            with self.subTest(text=text):
                before = len(self.all_rejected())
                status, body = self.raw_revoke(self.old, text, 'k-660-dup-%d' % n)
                self.assertEqual(422, status, body)
                self.assertIn(b'keep', body)
                self.assertFalse(self.revoked(self.old))
                self.assertEqual([], self.audits(self.old))
                self.assertEqual(1, len(self.all_rejected()) - before)
        self.assertIn(self.revoke(self.old, {'keep': self.new}, 'k-660-once').status, (200, 204))

    def test_the_deployment_doc_says_what_an_already_revoked_target_does(self):
        # codexrev SHOULD: the doc said "The target stays live" for every refusal, including an already-revoked one.
        from pathlib import Path
        text = ' '.join((Path(__file__).resolve().parents[1] / 'docs' / 'HTTP_DEPLOYMENT.md').read_text().split())
        start = text.index('That revoke takes one optional body field, `keep`')
        paragraph = text[start:start + 2200]
        self.assertNotIn('The target stays live;', paragraph)
        self.assertIn('already revoked stays revoked', paragraph)

    # -- kittrial-5bb.660 r2 (codexrev on r1) ------------------------------------------------------------------------
    def lock_free_now(self):
        import threading
        box = {}

        def try_lock():
            took = self.service.store.lock.acquire(timeout=0.5)
            if took:
                self.service.store.lock.release()
            box['took'] = took
        other = threading.Thread(target=try_lock)
        other.start()
        other.join(5)
        return box.get('took')

    def test_the_store_lock_is_held_at_the_kept_record_lookup_and_the_mutation(self):
        # codexrev 2: the r1 probe observed the lock at the check's ENTRY, then the real predicate ran. Here it is
        # observed inside the kept-record lookup itself, at the revocation WRITE on the target record (r3, codexrev on
        # r2: the prune's entry alone passed with the lock dropped only around that assignment), and at the prune.
        test = self
        seen = {'lookup': [], 'write': [], 'mutation': []}

        class ProbingRecord(dict):
            def __setitem__(self, key, value):
                if key == 'revoked' and value is True:
                    seen['write'].append(test.lock_free_now())
                return super().__setitem__(key, value)

        class Probing(dict):
            def get(self, key, default=None):
                if key == test.new:
                    seen['lookup'].append(test.lock_free_now())
                return super().get(key, default)
        state = self.service.state
        real_credentials = state['credentials']
        real_prune = type(self.service)._prune_agent_credentials

        def probe_prune(service, *args, **kwargs):
            seen['mutation'].append(test.lock_free_now())
            return real_prune(service, *args, **kwargs)
        from unittest import mock
        state['credentials'] = Probing(real_credentials)
        state['credentials'][self.old] = ProbingRecord(real_credentials[self.old])
        try:
            with mock.patch.object(type(self.service), '_prune_agent_credentials', autospec=True, side_effect=probe_prune):
                answer = self.revoke(self.old, {'keep': self.new}, 'k-660r2-lock')
        finally:
            merged = {key: dict(value) if isinstance(value, dict) else value
                      for key, value in state['credentials'].items()}
            state['credentials'] = real_credentials
            real_credentials.update(merged)
        self.assertIn(answer.status, (200, 204), answer.data)
        self.assertTrue(seen['lookup'], 'the kept record was never looked up')
        self.assertEqual([False] * len(seen['lookup']), seen['lookup'], 'the store lock was free at the kept-record lookup')
        self.assertTrue(seen['write'], 'the target record was never marked revoked')
        self.assertEqual([False] * len(seen['write']), seen['write'], 'the store lock was free at the revocation write')
        self.assertTrue(self.revoked(self.old))
        self.assertEqual([False], seen['mutation'], 'the store lock was free where the revocation is applied')

    def test_a_keep_named_twice_leaves_exactly_one_rejected_route_record(self):
        # codexrev 1: the r1 refusal wrote NO rejected route record; the shipped test compared with a null keep, which
        # writes none either. Exactly one, with the route's action and the reason; no revocation committed.
        before = len(self.all_rejected())
        status, body = self.raw_revoke(self.old, '{"keep": "%s", "keep": "%s"}' % (self.new, self.new), 'k-660r2-dup')
        self.assertEqual(422, status, body)
        records = self.all_rejected()[before:]
        self.assertEqual(1, len(records), records)
        self.assertEqual('agents.credentials.revoke', records[0].get('action'))
        self.assertTrue(records[0].get('reason'), records[0])
        self.assertFalse(self.revoked(self.old))
        self.assertEqual([], self.audits(self.old))

    def test_a_keep_named_twice_is_refused_before_a_receipt_replays(self):
        # codexrev 1: the request hash is taken from the decoded body, where the repeat has collapsed; a duplicated
        # keep must not replay the receipt of the same key's earlier single-keep success.
        first = self.revoke(self.old, {'keep': self.new}, 'k-660r2-replay')
        self.assertIn(first.status, (200, 204), first.data)
        status, body = self.raw_revoke(self.old, '{"keep": "%s", "keep": "%s"}' % (self.new, self.new), 'k-660r2-replay')
        self.assertEqual(422, status, body)


if __name__ == '__main__':
    unittest.main()
