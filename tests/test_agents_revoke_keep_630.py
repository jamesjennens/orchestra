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

if __name__ == '__main__':
    unittest.main()
