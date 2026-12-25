"""kittrial-5bb.674 S3 r6: REQUEST CHANGES r6 (contribution 01a27c2c) and its addendum (2026-12-20).

674r5-r01 (agy R5-01): on main, an account change skips every credential with an agent when the .631 policy has
revoke_agent_credentials_on_account_change=False. S3's contract (INTERVIEW_LINKS_DESIGN 2.6) is that interview
credentials end with the owner's account. So an interview credential, and any credential of a flagged interviewer
agent, is revoked by each of the three account changes, disable, password change and reset redeem, with the
policy False and with it True. An ordinary agent credential still follows the policy: kept when False, revoked
when True. The preview's impact and the audit entry agree with what the change does. Each path has its own test,
so restoring the policy skip on any one path fails that path's test.

674r5-pins (GLM R5-N2, agy R5-03): the interviewer's model history entry equals an ordinary agent's for the same
tool and model, and the response's model_first_seen_at is its created_at.
"""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import http_authority  # noqa: E402
from http_auth import token_hash  # noqa: E402
from test_http_agents import AgentHarness  # noqa: E402
import test_interviewer_674 as part1  # noqa: E402

INTERVIEW = http_authority.INTERVIEW_SCOPE


class AccountChangeCase(AgentHarness):
    """One account with three agent credentials: an ordinary agent's, the interview credential of a flagged
    interviewer, and an ordinary-scope credential planted on that same flagged agent."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()

    def policy(self, revoke):
        """The .631 Home profile with the account-change choice set explicitly, False or True."""
        answer = self.request('PATCH', '/v1/admin/agent-credential-policy',
                              {'profile': 'home', 'reason': 'r6 Home policy'}, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        answer = self.request('PATCH', '/v1/admin/agent-credential-policy',
                              {'profile': 'home', 'revoke_agent_credentials_on_account_change': revoke,
                               'reason': 'r6 account-change choice'}, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(revoke, answer.data['policy']['revoke_agent_credentials_on_account_change'])

    def plant(self, agent_id, scopes, interview_id=None):
        """A credential record of ``agent_id`` written straight into the state, as test_interviewer_674 does: no
        route issues an interview credential."""
        secret = 'planted-r6-' + agent_id + '-' + '-'.join(scopes)
        service = self.service
        with service.store.lock:
            agent = service.state['agents'][agent_id]
            credential_id = 'cred_%016x' % (abs(hash(secret)) % (1 << 64))
            record = {'id': credential_id, 'user_id': agent['owner'], 'project_id': None, 'agent_id': agent_id,
                      'label': 'planted', 'scopes': list(scopes), 'actor': service.agent_actor(agent),
                      'token_hash': token_hash(secret), 'created_at': '2026-12-07T00:00:00Z', 'last_used': None,
                      'revoked': False}
            record.update(service._agent_expiry_metadata(service._expiry_now()))
            if interview_id is not None:
                record['interview_id'] = interview_id
            service.state['credentials'][credential_id] = record
            service.state['credential_tokens'][token_hash(secret)] = credential_id
            service.store.save()
        return credential_id

    def account(self, name):
        """The account and its three credentials: ``ordinary``, ``interview`` and ``flagged`` (ids)."""
        password = name + '-password-1'
        user_id = self.create_account(self.admin, name, password)
        token = self.login(name, password)[0]
        _agent_id, _secret, made = self.agent_secret(token, name='Plain ' + name, projects=[], scopes=['read'])
        made_interviewer = self.request('POST', '/v1/agents', {'name': 'Asker ' + name, 'interviews': True},
                                        token=token)
        self.assertEqual(201, made_interviewer.status, made_interviewer.data)
        interviewer_id = made_interviewer.data['agent']['id']
        creds = {'ordinary': made['credential']['id'],
                 'interview': self.plant(interviewer_id, [INTERVIEW], interview_id='int_00000000000000r6'),
                 'flagged': self.plant(interviewer_id, ['read'])}
        return user_id, token, password, creds

    def event(self, action):
        return next(event for event in reversed(self.service.state['audit'])
                    if event['action'] == action and event['outcome'] == 'committed')

    def check(self, revoke, creds, preview, event):
        """The one rule, read three ways: the preview's dispositions, the state after the change, the audit."""
        always = (creds['interview'], creds['flagged'])
        disposition = {item['credential_id']: item['disposition'] for item in preview['agent_credentials']}
        for credential_id in always:
            self.assertEqual('revoke', disposition.get(credential_id), (credential_id, disposition))
        self.assertEqual('revoke' if revoke else 'keep', disposition.get(creds['ordinary']), disposition)
        credentials = self.service.state['credentials']
        for credential_id in always:
            self.assertIs(True, credentials[credential_id].get('revoked'), credential_id)
        self.assertIs(revoke, bool(credentials[creds['ordinary']].get('revoked')))
        target, kept = event['target_credential_ids'], event['kept_credential_ids']
        for credential_id in always:
            self.assertIn(credential_id, target, event)
            self.assertNotIn(credential_id, kept, event)
        self.assertEqual(not revoke, creds['ordinary'] in kept, event)
        self.assertEqual(revoke, creds['ordinary'] in target, event)


class DisableRevokesInterviewTests(AccountChangeCase):
    def test_disable_revokes_the_interview_credentials_whatever_the_policy(self):
        for revoke in (False, True):
            with self.subTest(revoke_agent_credentials_on_account_change=revoke):
                self.policy(revoke)
                user_id, _token, _password, creds = self.account('dis%d' % revoke)
                preview = self.request('POST', '/v1/accounts/%s/disable/preview' % user_id, {}, token=self.admin)
                self.assertEqual(200, preview.status, preview.data)
                answer = self.request('POST', '/v1/accounts/%s/disable' % user_id, {}, token=self.admin)
                self.assertEqual(200, answer.status, answer.data)
                self.check(revoke, creds, preview.data, self.event('accounts.disable'))


class PasswordChangeRevokesInterviewTests(AccountChangeCase):
    def test_a_password_change_revokes_the_interview_credentials_whatever_the_policy(self):
        for revoke in (False, True):
            with self.subTest(revoke_agent_credentials_on_account_change=revoke):
                self.policy(revoke)
                user_id, token, password, creds = self.account('pwd%d' % revoke)
                body = {'current_password': password, 'new_password': 'pwd%d-new-password-1' % revoke}
                preview = self.request('POST', '/v1/accounts/%s/password/preview' % user_id, body, token=token)
                self.assertEqual(200, preview.status, preview.data)
                answer = self.request('POST', '/v1/accounts/%s/password' % user_id, body, token=token)
                self.assertEqual(200, answer.status, answer.data)
                self.check(revoke, creds, preview.data, self.event('accounts.password'))


class ResetRedeemRevokesInterviewTests(AccountChangeCase):
    def test_a_reset_redeem_revokes_the_interview_credentials_whatever_the_policy(self):
        for revoke in (False, True):
            with self.subTest(revoke_agent_credentials_on_account_change=revoke):
                self.policy(revoke)
                name = 'rst%d' % revoke
                user_id, _token, _password, creds = self.account(name)
                issued = self.request('POST', '/v1/accounts/%s/reset' % user_id, {}, token=self.admin)
                self.assertEqual(201, issued.status, issued.data)
                body = {'identifier': name, 'reset_value': issued.data['reset_value'],
                        'new_password': name + '-redeemed-password-1'}
                preview = self.request('POST', '/v1/accounts/reset/redeem/preview', body)
                self.assertEqual(200, preview.status, preview.data)
                answer = self.request('POST', '/v1/accounts/reset/redeem', body)
                self.assertEqual(200, answer.status, answer.data)
                self.check(revoke, creds, preview.data, self.event('accounts.reset.redeem'))


class InterviewerModelPinTests(part1.InterviewerCase):
    """674r5-pins: new assertions beside r5's test (which is not edited)."""

    def test_the_interviewer_history_entry_equals_an_ordinary_agents_for_the_same_tool_and_model(self):
        made = {}
        for kind, body in (('interviewer', {'name': 'Asker', 'interviews': True}), ('ordinary', {'name': 'Plain'})):
            answer = self.request('POST', '/v1/agents', dict(body, model='claude-opus-5-5', tool='claude-code'),
                                  token=self.tokens['carl'])
            self.assertEqual(201, answer.status, answer.data)
            record = self.service.state['agents'][answer.data['agent']['id']]
            self.assertEqual(1, len(record['model_history']), record['model_history'])
            made[kind] = (answer.data['agent'], record)
        entries = {kind: record['model_history'][0] for kind, (_view, record) in made.items()}
        for field in ('model', 'normalized_model', 'harness'):
            with self.subTest(field=field):
                self.assertIsNotNone(entries['ordinary'].get(field), entries['ordinary'])
                self.assertEqual(entries['ordinary'].get(field), entries['interviewer'].get(field), entries)
        self.assertEqual('claude-code', entries['interviewer'].get('harness'))
        for kind, (view, record) in made.items():
            with self.subTest(kind=kind):
                self.assertEqual(record['created_at'], entries[kind].get('first_seen_at'))
                self.assertEqual(record['created_at'], view.get('model_first_seen_at'), view)
                self.assertEqual(view.get('created_at'), view.get('model_first_seen_at'), view)


if __name__ == '__main__':
    unittest.main()
