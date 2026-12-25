"""Regression pins for the account-change r9 review."""
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_client
from test_http_agents import AgentHarness
from test_http_web import WEB, run_node_module


class AccountChangeReviewR9Tests(AgentHarness):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()

    def make_user(self, name):
        password = name + '-password-1'
        user_id = self.create_account(self.admin, name, password)
        token = self.login(name, password)[0]
        return user_id, token, password

    def test_disable_history_and_project_audit_name_both_owner_ids(self):
        user_id, token, _ = self.make_user('audit-owner-r9')
        project = self.create_project(token, 'R9 audit')
        other_id, _, _ = self.make_user('audit-other-r9')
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
        self.assertEqual({agent_id, second_agent_id}, set(event['owner_agent_ids']))
        audit = self.request('GET', '/v1/projects/%s/audit' % project, token=self.admin)
        self.assertEqual(200, audit.status, audit.data)
        for owned_id in (agent_id, second_agent_id):
            with self.subTest(owner_id=owned_id):
                history = self.request('GET', '/v1/agents/%s/history' % owned_id, token=self.admin)
                self.assertEqual(200, history.status, history.data)
                self.assertIn('owner account disabled', [row['kind'] for row in history.data['items']])
                self.assertTrue(any(row.get('action') == 'accounts.disable'
                                    and row.get('agent', {}).get('id') == owned_id
                                    for row in audit.data['items']), audit.data)


class ClientRouteGuardR9Tests(unittest.TestCase):
    def test_noncanonical_or_invalid_account_change_targets_never_send(self):
        client = http_client.Client('http://127.0.0.1:8080')
        paths = (
            '/v1/accounts/usr%201/password',
            '/v1/accounts/usr%201/disable',
            '/v1/accounts/usr%201/reset/redeem',
            '/v1/accounts/usr_123/pass%77ord',
            '/%76%31/accounts/usr_123/disable',
            '/v1/accounts/usr_123%2freset/redeem',
            '/v1/accounts/bad id/password',
            '/v1/accounts/-bad/password',
            '/v1/accounts/' + 'a' * 129 + '/disable',
        )
        for path in paths:
            for preview in (True, False):
                for suffix in ('', '?source=preview-test'):
                    with self.subTest(path=path, preview=preview, suffix=suffix), \
                            mock.patch.object(client, '_connection') as connection:
                        with self.assertRaisesRegex(ValueError, 'canonical'):
                            client.request('POST', path + suffix, {'preview': preview})
                        connection.assert_not_called()

    def test_escaped_separators_in_any_account_post_never_send(self):
        client = http_client.Client('http://127.0.0.1:8080')
        paths = (
            '/v1/accounts/usr%2F1/password',
            '/v1/accounts/usr%2f1/disable',
            '/v1/accounts/x%2F..%2Fusr_123/reset/redeem',
        )
        for path in paths:
            for preview in (True, False, 1):
                for suffix in ('', '?source=preview-test'):
                    with self.subTest(path=path, preview=preview, suffix=suffix), \
                            mock.patch.object(client, '_connection') as connection:
                        with self.assertRaisesRegex(ValueError, 'canonical'):
                            client.request('POST', path + suffix, {'preview': preview})
                        connection.assert_not_called()

    def test_raw_controls_in_account_post_targets_never_send(self):
        client = http_client.Client('http://127.0.0.1:8080')
        for control in ('\t', '\r', '\n'):
            path = '/v1/accounts/usr_123' + control + '/password'
            for preview in (True, False):
                with self.subTest(control=repr(control), preview=preview), \
                        mock.patch.object(client, '_connection') as connection:
                    with self.assertRaisesRegex(ValueError, 'canonical'):
                        client.request('POST', path, {'preview': preview})
                    connection.assert_not_called()

    def test_grammar_boundaries_and_encoded_queries_keep_canonical_requests(self):
        client = http_client.Client('http://127.0.0.1:8080')
        valid = (
            '/v1/accounts/' + 'a' * 128 + '/reset/redeem',
            '/v1/accounts/usr_123/password?q=a%2Fb',
        )
        for path in valid:
            with self.subTest(valid_path=path):
                connection = mock.Mock()
                connection.getresponse.return_value.status = 200
                connection.getresponse.return_value.read.return_value = b'{}'
                connection.getresponse.return_value.getheaders.return_value = []
                with mock.patch.object(client, '_connection', return_value=connection):
                    client.request('POST', path, {'preview': True, 'other': 'kept'})
                method, sent_path = connection.request.call_args.args[:2]
                base, separator, query = path.partition('?')
                self.assertEqual('POST', method)
                self.assertEqual(base + '/preview' + separator + query, sent_path)
                self.assertEqual({'other': 'kept'},
                                 json.loads(connection.request.call_args.kwargs['body']))
        invalid = (
            '/v1/accounts/bad id/reset/redeem',
            '/v1/accounts/-bad/reset/redeem',
            '/v1/accounts/' + 'a' * 129 + '/reset/redeem',
        )
        for path in invalid:
            for preview in (True, False):
                with self.subTest(invalid_path=path, preview=preview), \
                        mock.patch.object(client, '_connection') as connection:
                    with self.assertRaisesRegex(ValueError, 'canonical'):
                        client.request('POST', path, {'preview': preview})
                    connection.assert_not_called()

    def test_account_change_helpers_refuse_only_path_changing_ids_before_sending(self):
        client = http_client.Client('http://127.0.0.1:8080')
        hostile = ['usr/1', 'usr\\1', 'usr%2F1', 'usr%2f1', 'x%2F..%2Fusr_123', '.', '..']
        hostile += ['usr' + chr(value) + '1' for value in (*range(32), *range(127, 160))]
        for user_id in hostile:
            for helper in ('change_password', 'disable_account'):
                for preview in (True, False, 1):
                    error = TypeError if type(preview) is int else ValueError
                    message = 'preview must be a boolean' if type(preview) is int else 'canonical'
                    with self.subTest(user_id=repr(user_id), helper=helper, preview=preview), \
                            mock.patch.object(client, 'request') as request:
                        with self.assertRaisesRegex(error, message):
                            if helper == 'change_password':
                                client.change_password(user_id, 'new-password', preview=preview)
                            else:
                                client.disable_account(user_id, preview=preview)
                        request.assert_not_called()
        for user_id in ('usr 1', 'bad id', '-bad', 'a' * 129):
            for helper in ('change_password', 'disable_account'):
                for preview in (True, False):
                    with self.subTest(legacy_id=user_id, helper=helper, preview=preview), \
                            mock.patch.object(client, 'request', return_value={}) as request:
                        if helper == 'change_password':
                            client.change_password(user_id, 'new-password', preview=preview)
                        else:
                            client.disable_account(user_id, preview=preview)
                        request.assert_called_once()


class AccountChangeReviewR9NodeTests(unittest.TestCase):
    def _run(self, group):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        tests = Path(__file__).resolve().parent
        with mock.patch.dict(os.environ, {'R9_ONLY': group}):
            done = run_node_module(self, node, 'await import(process.argv[1])',
                                   (tests / 'web_account_change_review_r9.mjs').as_uri(),
                                   (tests / 'web_dom_shim.mjs').as_uri(),
                                   (WEB / 'js' / 'views' / 'admin.js').as_uri(),
                                   (WEB / 'js' / 'views' / 'auth.js').as_uri())
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        observed = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual({'ok': True, 'checks': 'r9 policy failures, revisions and consent pins'}, observed)

    def test_row_policy_survives_an_older_failed_panel_read(self):
        self._run('policy-row-then-panel-failure')

    def test_saved_policy_survives_a_later_failed_read(self):
        self._run('policy-save-then-read-failure')

    def test_all_failed_policy_reads_show_error_then_retry_draws_editor(self):
        self._run('policy-all-reads-fail-then-retry')

    def test_policy_change_during_disable_preview_drops_consent(self):
        self._run('disable-preview-policy-change')

    def test_policy_change_during_disable_confirmation_drops_consent(self):
        self._run('disable-confirm-policy-change')

    def test_row_read_policy_change_during_preview_asks_again_visibly(self):
        self._run('disable-preview-row-policy-change')

    def test_row_read_policy_change_during_confirmation_asks_again_visibly(self):
        self._run('disable-confirm-row-policy-change')

    def test_invalid_preview_after_policy_change_shows_not_disabled_banner(self):
        self._run('disable-invalid-preview-after-policy-change')

    def test_same_policy_row_read_during_preview_keeps_confirmation_valid(self):
        self._run('disable-preview-same-policy-row-read')

    def test_same_policy_row_read_during_confirmation_keeps_consent_valid(self):
        self._run('disable-confirm-same-policy-row-read')

    def test_consecutive_disable_with_same_policy_row_read_asks_and_sends(self):
        self._run('consecutive-disable-same-policy-row-read')

    def test_save_epoch_changes_when_the_save_completes(self):
        self._run('policy-save-epoch')

    def test_queued_saves_run_in_order_after_the_second_resolves(self):
        self._run('policy-save-order')

    def test_edit_restore_during_redemption_preview_drops_consent(self):
        self._run('redemption-preview-edit-restore')


if __name__ == '__main__':
    unittest.main()
