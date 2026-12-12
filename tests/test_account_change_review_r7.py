"""Regression pins for the account-change r7 security review."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from test_http_agents import AgentHarness


class AccountChangeReviewR7Tests(AgentHarness):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()

    def make_user(self, name):
        password = name + '-password-1'
        user_id = self.create_account(self.admin, name, password)
        token = self.login(name, password)[0]
        return user_id, token, password

    def test_r6_02_disable_history_names_an_owned_agent_without_a_live_credential(self):
        user_id, token, _ = self.make_user('audit-owner-r7')
        project = self.create_project(token, 'R7 audit')
        other_id, _, _ = self.make_user('audit-other-r7')
        added = self.request('PUT', '/v1/projects/%s/members/%s' % (project, other_id),
                             {'role': 'owner'}, token=self.admin)
        self.assertIn(added.status, (200, 201), added.data)
        agent_id, _, made = self.agent_secret(token, name='Revoked Kestrel', projects=[project])
        credential_id = made['credential']['id']
        revoked = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (agent_id, credential_id),
                               {}, token=token)
        self.assertIn(revoked.status, (200, 204), revoked.data)

        disabled = self.request('POST', '/v1/accounts/%s/disable' % user_id, {}, token=self.admin)
        self.assertEqual(200, disabled.status, disabled.data)
        event = next(event for event in reversed(self.service.state['audit'])
                     if event['action'] == 'accounts.disable' and event['outcome'] == 'committed')
        self.assertEqual([], event['agent_ids'])
        self.assertEqual([agent_id], event['owner_agent_ids'])

        history = self.request('GET', '/v1/agents/%s/history' % agent_id, token=self.admin)
        self.assertEqual(200, history.status, history.data)
        self.assertIn('owner account disabled', [row['kind'] for row in history.data['items']])
        audit = self.request('GET', '/v1/projects/%s/audit' % project, token=self.admin)
        self.assertEqual(200, audit.status, audit.data)
        self.assertTrue(any(row.get('action') == 'accounts.disable'
                            and row.get('agent', {}).get('id') == agent_id
                            for row in audit.data['items']), audit.data)

    def test_r6_03_final_password_and_disable_reject_non_bool_previews_without_change(self):
        user_id, token, password = self.make_user('preview-r7')
        original_password = self.service.state['users'][user_id]['password']
        cases = (
            ('password', token, {'current_password': password, 'new_password': 'preview-r7-new-password'}),
            ('disable', self.admin, {}),
        )
        for operation, auth, fields in cases:
            for value in (1, 'yes'):
                with self.subTest(operation=operation, value=value):
                    answer = self.request('POST', '/v1/accounts/%s/%s' % (user_id, operation),
                                          dict(fields, preview=value), token=auth)
                    self.assertEqual(422, answer.status, answer.data)
                    self.assertEqual('invalid_payload', answer.data['error']['code'])
                    self.assertIn('preview must be a boolean', answer.data['error']['message'])
                    self.assertEqual(original_password, self.service.state['users'][user_id]['password'])
                    self.assertFalse(self.service.state['users'][user_id]['disabled'])


if __name__ == '__main__':
    unittest.main()
