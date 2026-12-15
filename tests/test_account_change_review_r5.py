"""Regression pins for the account-change r5 security review."""
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_auth
import http_client
from test_authority_save_failure import SaveFails
from test_http_agents import AgentHarness
from test_signin_hardening import ServerCase


class AccountChangeReviewR5Tests(AgentHarness):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()

    def make_user(self, name):
        password = name + '-password-1'
        user_id = self.create_account(self.admin, name, password)
        token = self.login(name, password)[0]
        return user_id, token, password

    def make_agent(self, token, name):
        agent_id, _, made = self.agent_secret(token, name=name, projects=[], scopes=['read'])
        return agent_id, made['credential']['id']

    def event(self, action, outcome='committed'):
        return next(event for event in reversed(self.service.state['audit'])
                    if event['action'] == action and event['outcome'] == outcome)

    def home_policy(self, revoke=False):
        answer = self.request('PATCH', '/v1/admin/agent-credential-policy',
                              {'profile': 'home', 'reason': 'r5 Home policy'}, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        answer = self.request('PATCH', '/v1/admin/agent-credential-policy',
                              {'profile': 'home', 'revoke_agent_credentials_on_account_change': revoke,
                               'reason': 'r5 Home revocation choice'}, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(answer.data['policy']['revoke_agent_credentials_on_account_change'], revoke)

    def test_merge_637_revocation_end_records_and_home_keep(self):
        original_end = '2026-01-02T03:04:05Z'
        for keep_agent, already_revoked in ((False, False), (True, False), (False, True)):
            with self.subTest(keep_agent=keep_agent, already_revoked=already_revoked):
                self.home_policy(revoke=not keep_agent)
                name = 'merge-637-%s-%s' % (int(keep_agent), int(already_revoked))
                user_id, token, _ = self.make_user(name)
                plain_id = 'credential_plain_' + name
                self.service.state['credentials'][plain_id] = {
                    'id': plain_id, 'user_id': user_id, 'revoked': False,
                }
                agent_id, agent_credential_id = self.make_agent(token, 'Merge 637')
                if already_revoked:
                    agent_credential = self.service.state['credentials'][agent_credential_id]
                    agent_credential['revoked'] = True
                    agent_credential['revoked_at'] = original_end
                    self.service.state['agents'][agent_id]['last_credential_ended_at'] = original_end
                self.store.save()

                answer = self.request('POST', '/v1/accounts/%s/disable' % user_id, {}, token=self.admin)
                self.assertEqual(200, answer.status, answer.data)
                plain = self.service.state['credentials'][plain_id]
                agent_credential = self.service.state['credentials'][agent_credential_id]
                agent = self.service.state['agents'][agent_id]
                self.assertTrue(plain['revoked'])
                self.assertIsInstance(plain.get('revoked_at'), str)
                if keep_agent:
                    self.assertFalse(agent_credential['revoked'])
                    self.assertNotIn('revoked_at', agent_credential)
                    self.assertNotIn('last_credential_ended_at', agent)
                elif already_revoked:
                    self.assertEqual(original_end, agent_credential['revoked_at'])
                    self.assertEqual(original_end, agent['last_credential_ended_at'])
                else:
                    self.assertTrue(agent_credential['revoked'])
                    self.assertIsInstance(agent_credential.get('revoked_at'), str)
                    self.assertEqual(agent_credential['revoked_at'], agent['last_credential_ended_at'])

    def test_cr02_distinct_previews_do_not_mutate_and_final_routes_still_work(self):
        user_id, token, password = self.make_user('preview-r5')
        reset = self.request('POST', '/v1/accounts/%s/reset' % user_id, {}, token=self.admin)
        self.assertEqual(201, reset.status, reset.data)
        value = reset.data['reset_value']
        old_password = self.service.state['users'][user_id]['password']
        body = {'current_password': password, 'new_password': 'preview-r5-new-password'}
        password_preview = self.request('POST', '/v1/accounts/%s/password/preview' % user_id,
                                        body, token=token)
        self.assertEqual(200, password_preview.status, password_preview.data)
        self.assertIs(password_preview.data['preview'], True)
        disable_preview = self.request('POST', '/v1/accounts/%s/disable/preview' % user_id,
                                       {}, token=self.admin)
        self.assertEqual(200, disable_preview.status, disable_preview.data)
        self.assertIs(disable_preview.data['preview'], True)
        redeem_body = {'identifier': 'preview-r5', 'reset_value': value,
                       'new_password': 'preview-r5-redeemed-password'}
        redeem_preview = self.request('POST', '/v1/accounts/reset/redeem/preview', redeem_body)
        self.assertEqual(200, redeem_preview.status, redeem_preview.data)
        self.assertIs(redeem_preview.data['preview'], True)
        self.assertEqual(old_password, self.service.state['users'][user_id]['password'])
        self.assertFalse(self.service.state['users'][user_id]['disabled'])
        self.assertFalse(self.service.state['reset_tokens'][http_auth.token_hash(value)]['used'])
        redeemed = self.request('POST', '/v1/accounts/reset/redeem', redeem_body)
        self.assertEqual(200, redeemed.status, redeemed.data)
        self.assertTrue(self.service.state['reset_tokens'][http_auth.token_hash(value)]['used'])

    def test_cr03_home_required_revocation_refuses_keep_through_real_service(self):
        self.home_policy(revoke=True)
        user_id, _, _ = self.make_user('home-required-r5')
        before = set(self.service.state['reset_tokens'])
        refused = self.request('POST', '/v1/accounts/%s/reset' % user_id,
                               {'revoke_agent_credentials_on_account_change': False}, token=self.admin)
        self.assertEqual(422, refused.status, refused.data)
        self.assertEqual(before, set(self.service.state['reset_tokens']))
        issued = self.request('POST', '/v1/accounts/%s/reset' % user_id,
                              {'revoke_agent_credentials_on_account_change': True}, token=self.admin)
        self.assertEqual(201, issued.status, issued.data)
        self.assertIs(issued.data['revoke_agent_credentials_on_account_change'], True)

    def test_cr04_issue_projects_ids_and_redeem_records_final_ids(self):
        user_id, token, _ = self.make_user('audit-issue-r5')
        agent_id, credential_id = self.make_agent(token, 'Issue projection')
        issued = self.request('POST', '/v1/accounts/%s/reset' % user_id,
                              {'revoke_agent_credentials_on_account_change': True}, token=self.admin)
        self.assertEqual(201, issued.status, issued.data)
        event = self.event('accounts.reset')
        self.assertEqual([credential_id], event['projected_target_credential_ids'])
        self.assertEqual([], event['projected_kept_credential_ids'])
        self.assertEqual([agent_id], event['projected_agent_ids'])
        self.assertNotIn('target_credential_ids', event)
        self.assertNotIn('agent_ids', event)
        self.assertIs(event['revoke_agent_credentials_on_account_change'], True)
        self.assertIs(event['withdrawn_previous_reset'], False)
        self.assertFalse(self.service.state['credentials'][credential_id]['revoked'])
        redeemed = self.request('POST', '/v1/accounts/reset/redeem',
                                {'identifier': 'audit-issue-r5', 'reset_value': issued.data['reset_value'],
                                 'new_password': 'audit-issue-r5-new-password'})
        self.assertEqual(200, redeemed.status, redeemed.data)
        final = self.event('accounts.reset.redeem')
        self.assertEqual([credential_id], final['target_credential_ids'])
        self.assertNotIn('projected_target_credential_ids', final)
        self.assertTrue(self.service.state['credentials'][credential_id]['revoked'])

    def test_cr04_failed_superseding_issue_records_withdrawal_and_projection(self):
        user_id, token, _ = self.make_user('audit-withdrawn-r5')
        _, credential_id = self.make_agent(token, 'Withdrawn projection')
        first = self.request('POST', '/v1/accounts/%s/reset' % user_id, {}, token=self.admin)
        self.assertEqual(201, first.status, first.data)
        first_digest = http_auth.token_hash(first.data['reset_value'])
        superseding = lambda state: first_digest not in state['reset_tokens'] and len(state['reset_tokens']) == 1
        with SaveFails(self.store, when=superseding) as fault:
            failed = self.request('POST', '/v1/accounts/%s/reset' % user_id, {}, token=self.admin)
        self.assertEqual(0, fault.count)
        self.assertEqual(500, failed.status, failed.data)
        event = self.event('accounts.reset', 'committed-unsaved')
        self.assertIs(event['withdrawn_previous_reset'], True)
        self.assertEqual([credential_id], event['projected_target_credential_ids'])
        self.assertNotIn('target_credential_ids', event)
        self.assertEqual({}, self.service.state['reset_tokens'])

    def test_cr05_saver_thread_sees_complete_redeem_audit(self):
        user_id, _, _ = self.make_user('audit-atomic-r5')
        issued = self.request('POST', '/v1/accounts/%s/reset' % user_id, {}, token=self.admin)
        self.assertEqual(201, issued.status, issued.data)
        saved = []
        real_audit = self.service.audit

        def audit_and_save(*args, **kwargs):
            event = real_audit(*args, **kwargs)
            if event['action'] == 'accounts.reset.redeem' and event['outcome'] == 'committed':
                saver = threading.Thread(target=self.store.save)
                saver.start()
                saver.join(10)
                self.assertFalse(saver.is_alive())
                saved.append(json.loads(self.store.path.read_text(encoding='utf-8')))
            return event

        with mock.patch.object(self.service, 'audit', side_effect=audit_and_save):
            answer = self.request('POST', '/v1/accounts/reset/redeem',
                                  {'identifier': 'audit-atomic-r5',
                                   'reset_value': issued.data['reset_value'],
                                   'new_password': 'audit-atomic-r5-new-password'})
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(1, len(saved))
        event = next(event for event in saved[0]['audit']
                     if event['action'] == 'accounts.reset.redeem' and event['outcome'] == 'committed')
        self.assertIn('target_credential_ids', event)
        self.assertIn('agent_ids', event)
        self.assertIs(event['revoke_agent_credentials_on_account_change'], True)

    def test_cr05_saver_thread_sees_complete_generic_committed_unsaved_audit(self):
        user_id, token, password = self.make_user('audit-atomic-failure-r5')
        old_password = self.service.state['users'][user_id]['password']
        changed = lambda state: state['users'][user_id]['password'] != old_password
        saved = []
        real_audit = self.service.audit

        def audit_and_save(*args, **kwargs):
            event = real_audit(*args, **kwargs)
            if event['action'] == 'accounts.password' and event['outcome'] == 'committed-unsaved':
                saver = threading.Thread(target=self.store.save)
                saver.start()
                saver.join(10)
                self.assertFalse(saver.is_alive())
                saved.append(json.loads(self.store.path.read_text(encoding='utf-8')))
            return event

        with SaveFails(self.store, when=changed) as fault, \
                mock.patch.object(self.service, 'audit', side_effect=audit_and_save):
            answer = self.request('POST', '/v1/accounts/%s/password' % user_id,
                                  {'current_password': password,
                                   'new_password': 'audit-atomic-failure-r5-new-password'}, token=token)
        self.assertEqual(0, fault.count)
        self.assertEqual(500, answer.status, answer.data)
        self.assertEqual(1, len(saved))
        event = next(event for event in saved[0]['audit']
                     if event['action'] == 'accounts.password' and event['outcome'] == 'committed-unsaved')
        self.assertIn('target_credential_ids', event)
        self.assertIn('agent_ids', event)
        self.assertIs(event['revoke_agent_credentials_on_account_change'], True)

    def test_cr06_agent_ids_are_exact_and_disable_owner_ids_are_separate(self):
        self.home_policy(revoke=False)
        for operation in ('password', 'redeem', 'disable'):
            with self.subTest(operation=operation):
                name = 'audit-agents-' + operation
                user_id, token, password = self.make_user(name)
                first_agent, first_credential = self.make_agent(token, 'Affected ' + operation)
                second_agent, second_credential = self.make_agent(token, 'Unaffected ' + operation)
                self.service.state['credentials'][second_credential]['revoked'] = True
                self.store.save()
                if operation == 'password':
                    answer = self.request('POST', '/v1/accounts/%s/password' % user_id,
                                          {'current_password': password,
                                           'new_password': name + '-new-password'}, token=token)
                    action = 'accounts.password'
                elif operation == 'redeem':
                    issued = self.request('POST', '/v1/accounts/%s/reset' % user_id,
                                          {'revoke_agent_credentials_on_account_change': False},
                                          token=self.admin)
                    self.assertEqual(201, issued.status, issued.data)
                    answer = self.request('POST', '/v1/accounts/reset/redeem',
                                          {'identifier': name, 'reset_value': issued.data['reset_value'],
                                           'new_password': name + '-new-password'})
                    action = 'accounts.reset.redeem'
                else:
                    answer = self.request('POST', '/v1/accounts/%s/disable' % user_id, {}, token=self.admin)
                    action = 'accounts.disable'
                self.assertEqual(200, answer.status, answer.data)
                event = self.event(action)
                self.assertEqual([first_agent], event['agent_ids'])
                self.assertEqual([first_credential], event['kept_credential_ids'])
                if operation == 'disable':
                    self.assertEqual(sorted([first_agent, second_agent]), event['owner_agent_ids'])
                else:
                    self.assertNotIn('owner_agent_ids', event)


class ReleasedServerPreviewStubTests(unittest.TestCase):
    def test_cr02_python_previews_are_refused_by_a_released_server_without_mutation_calls(self):
        client = http_client.Client('http://127.0.0.1:8080')
        calls = []

        class ReleasedConnection:
            status = 404

            def request(self, method, path, body=None, headers=None):
                calls.append((method, path, json.loads(body) if body else None))

            def getresponse(self):
                return self

            def read(self):
                return b'{"error":{"code":"not_found","message":"Released server has no preview route"}}'

            def getheaders(self):
                return []

            def close(self):
                pass

        previews = (
            lambda: client.change_password('usr_1', 'new-password', 'current-password', preview=True),
            lambda: client.redeem_reset('alex', 'reset-code', 'new-password', preview=True),
            lambda: client.disable_account('usr_1', preview=True),
        )
        with mock.patch.object(client, '_connection', return_value=ReleasedConnection()):
            for preview in previews:
                with self.subTest(call=len(calls)):
                    with self.assertRaises(http_client.HttpApiError) as caught:
                        preview()
                    self.assertEqual(404, caught.exception.status)
        self.assertEqual([
            '/v1/accounts/usr_1/password/preview',
            '/v1/accounts/reset/redeem/preview',
            '/v1/accounts/usr_1/disable/preview',
        ], [path for _, path, _ in calls])
        self.assertTrue(all(path.endswith('/preview') for _, path, _ in calls))
        self.assertTrue(all('preview' not in body for _, _, body in calls))


class SlowModeFinalRetryR5Tests(ServerCase):
    def test_cr07_preview_then_429_wait_then_final_succeeds_without_another_preview(self):
        self.make_account('slow-r5', 'slow-r5-old-password')
        user_id = self.service.state['usernames']['slow-r5']
        issued = self.request('POST', '/v1/accounts/%s/reset' % user_id, {}, self.admin['bearer'])
        self.assertEqual(201, issued[0], issued[1])
        value = issued[1]['reset_value']
        source = self.address()
        headers = {'X-Forwarded-For': source}
        self.service._failures_account['slow-r5'] = [self.clock()] * http_auth.ACCOUNT_FAIL_LIMIT
        body = {'identifier': 'slow-r5', 'reset_value': value,
                'new_password': 'slow-r5-new-password'}
        preview = self.request('POST', '/v1/accounts/reset/redeem/preview', body, headers)
        self.assertEqual(200, preview[0], preview[1])
        self.assertIs(preview[1]['preview'], True)
        refused = self.request('POST', '/v1/accounts/reset/redeem', body, headers)
        self.assertEqual(429, refused[0], refused[1])
        self.assertFalse(self.service.state['reset_tokens'][http_auth.token_hash(value)]['used'])
        self.clock.advance(http_auth.ACCOUNT_SLOT_SECONDS)
        final = self.request('POST', '/v1/accounts/reset/redeem', body, headers)
        self.assertEqual(200, final[0], final[1])
        self.assertTrue(self.service.state['reset_tokens'][http_auth.token_hash(value)]['used'])
