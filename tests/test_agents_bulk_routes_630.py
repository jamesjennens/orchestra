"""kittrial-5bb.630: what the Agents table's bulk actions send, against the real routes (C7: a regression pin).

The table's bulk extend and "Revoke old keys" send one existing request per key (POST
/v1/agents/AID/credentials/CID/extend and .../revoke), each with its own Idempotency-Key. The server is unchanged by
.630, so this passes on the base too: it pins that the routes keep refusing another owner's agent and write exactly
one audit event per key, which is what makes a client-side batch safe.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unittest import mock  # noqa: E402

import test_http_agents as agents  # noqa: E402
from test_agent_credential_lifetime import DAY, Service90  # noqa: E402


class BulkRoutes(agents.AgentHarness):
    # The lifetime harness's clock and 90-day service, without inheriting its own tests.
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
        self.a_agent, _, made = self.agent_secret(self.alice, name='Alice agent', scopes=['read'])
        self.a_first = made['credential']['id']
        second = self.request('POST', '/v1/agents/%s/credentials' % self.a_agent, {'label': 'second', 'scopes': ['read']},
                              token=self.alice)
        self.assertEqual(201, second.status, second.data)
        self.a_second = second.data['credential']['id']
        self.b_agent, _, made = self.agent_secret(self.bob, name='Bob agent', scopes=['read'])
        self.b_key = made['credential']['id']

    def events(self, action, credential):
        return [e for e in self.service.state['audit'] if e.get('action') == action and e.get('outcome') == 'committed'
                and e.get('target_credential_id') == credential]

    def call(self, verb, agent, credential, token, key):
        return self.request('POST', '/v1/agents/%s/credentials/%s/%s' % (agent, credential, verb), {}, token=token, key=key)

    def test_bulk_extend_is_one_audit_event_per_key_and_refuses_another_owners_agent(self):
        self.tick[0] += DAY
        self.alice = self.login('alice', 'synthetic-password-1')[0]   # a day on: sign in again
        for n, credential in enumerate((self.a_first, self.a_second)):
            self.assertEqual(200, self.call('extend', self.a_agent, credential, self.alice, 'batch-1-%d' % n).status)
        # A retry of the batch with the same keys extends nothing twice.
        for n, credential in enumerate((self.a_first, self.a_second)):
            self.assertEqual(200, self.call('extend', self.a_agent, credential, self.alice, 'batch-1-%d' % n).status)
        self.assertEqual([1, 1], [len(self.events('agents.credentials.extended', c)) for c in (self.a_first, self.a_second)])
        before = dict(self.service.state['credentials'][self.b_key])
        refused = self.call('extend', self.b_agent, self.b_key, self.alice, 'batch-1-x')
        self.assertIn(refused.status, (403, 404), refused.data)
        self.assertEqual(before, self.service.state['credentials'][self.b_key])
        self.assertEqual([], self.events('agents.credentials.extended', self.b_key))

    def test_revoke_old_keys_is_one_audit_event_per_key_and_refuses_another_owners_agent(self):
        self.assertIn(self.call('revoke', self.a_agent, self.a_first, self.alice, 'revoke-1-0').status, (200, 204))
        self.assertTrue(self.service.state['credentials'][self.a_first]['revoked'])
        self.assertFalse(self.service.state['credentials'][self.a_second]['revoked'])
        self.assertEqual(1, len(self.events('agents.credentials.revoked', self.a_first)))
        refused = self.call('revoke', self.b_agent, self.b_key, self.alice, 'revoke-1-x')
        self.assertIn(refused.status, (403, 404), refused.data)
        self.assertFalse(self.service.state['credentials'][self.b_key]['revoked'])
        self.assertEqual([], self.events('agents.credentials.revoked', self.b_key))


if __name__ == '__main__':
    unittest.main()
