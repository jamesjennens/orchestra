"""Regression pins for the account-change r7 security review."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_client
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
        second_agent_id, _, second_made = self.agent_secret(token, name='Revoked Falcon', projects=[project])
        for owned_id, credential in ((agent_id, made['credential']), (second_agent_id, second_made['credential'])):
            revoked = self.request('POST', '/v1/agents/%s/credentials/%s/revoke'
                                   % (owned_id, credential['id']), {}, token=token)
            self.assertIn(revoked.status, (200, 204), revoked.data)

        disabled = self.request('POST', '/v1/accounts/%s/disable' % user_id, {}, token=self.admin)
        self.assertEqual(200, disabled.status, disabled.data)
        event = next(event for event in reversed(self.service.state['audit'])
                     if event['action'] == 'accounts.disable' and event['outcome'] == 'committed')
        self.assertEqual([], event['agent_ids'])
        self.assertEqual({agent_id, second_agent_id}, set(event['owner_agent_ids']))
        self.assertEqual(2, len(event['owner_agent_ids']))

        history = self.request('GET', '/v1/agents/%s/history' % agent_id, token=self.admin)
        self.assertEqual(200, history.status, history.data)
        self.assertIn('owner account disabled', [row['kind'] for row in history.data['items']])
        audit = self.request('GET', '/v1/projects/%s/audit' % project, token=self.admin)
        self.assertEqual(200, audit.status, audit.data)
        self.assertTrue(any(row.get('action') == 'accounts.disable'
                            and row.get('agent', {}).get('id') == agent_id
                            for row in audit.data['items']), audit.data)

    def test_r7_multi_slash_previews_use_the_real_preview_route_without_change(self):
        user_id, _, password = self.make_user('multi-slash-r7')
        original_password = self.service.state['users'][user_id]['password']
        client = http_client.Client('http://127.0.0.1:%s' % self.port)
        client.token = self.admin
        for prefix in ('//', '///', '////', '/////'):
            with self.subTest(prefix=prefix):
                answer = client.request('POST', prefix + 'v1/accounts/%s/password' % user_id,
                                        {'current_password': password,
                                         'new_password': 'multi-slash-r7-new-password',
                                         'preview': True})
                self.assertIs(True, answer['preview'])
                self.assertEqual(original_password, self.service.state['users'][user_id]['password'])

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


class ClientRouteGuardR7Tests(unittest.TestCase):
    def test_r6_client_route_guard_parses_queries_and_exact_id_redemption(self):
        client = http_client.Client('http://127.0.0.1:8080')
        paths = (
            '/v1/accounts/usr_123/password',
            '/v1/accounts/usr_123/disable',
            '/v1/accounts/reset/redeem',
            '/v1/accounts/usr_123/reset/redeem',
        )
        multi_slash = tuple(prefix + path.lstrip('/') for path in paths for prefix in ('//', '///', '////', '/////'))
        encoded = (
            '/v1/accounts/usr%201/password',
            '/v1/accounts/usr%201/disable',
            '/v1/accounts/usr%201/reset/redeem',
            '/v1/accounts/usr_123/pass%77ord',
            '/%76%31/accounts/usr_123/disable',
        )
        for path in paths + multi_slash + encoded:
            for suffix in ('', '?source=preview-test'):
                for value in (1, 'true', 'false', None, 0):
                    with self.subTest(path=path, suffix=suffix, value=value), \
                            mock.patch.object(client, '_connection') as connection:
                        with self.assertRaisesRegex(TypeError, 'preview must be a boolean'):
                            client.request('POST', path + suffix, {'preview': value})
                        connection.assert_not_called()

        class Connection:
            status = 200

            def __init__(self):
                self.calls = []

            def request(self, method, path, body=None, headers=None):
                self.calls.append((method, path, json.loads(body)))

            def getresponse(self):
                return self

            def read(self):
                return b'{}'

            def getheaders(self):
                return []

            def close(self):
                pass

        for path in paths + multi_slash:
            for suffix in ('', '?source=preview-test'):
                with self.subTest(preview=True, path=path, suffix=suffix):
                    connection = Connection()
                    body = {'preview': True, 'other': 'kept'}
                    with mock.patch.object(client, '_connection', return_value=connection):
                        client.request('POST', path + suffix, body)
                    self.assertEqual({'preview': True, 'other': 'kept'}, body)
                    base, separator, query = path.partition('?')
                    expected = '/' + base.lstrip('/') + '/preview' + (separator + query if separator else suffix)
                    self.assertEqual([('POST', expected, {'other': 'kept'})], connection.calls)

        for path in encoded:
            for value in (True, False):
                with self.subTest(noncanonical=True, path=path, value=value), \
                        mock.patch.object(client, '_connection') as connection:
                    with self.assertRaisesRegex(ValueError, 'canonical'):
                        client.request('POST', path, {'preview': value})
                    connection.assert_not_called()


if __name__ == '__main__':
    unittest.main()
