"""kittrial-5bb.674 S3 r3: the review of r2 (agyrev S1-S4, codexrev; request-changes 01a253ee).

- s3-wizard-grantable (CODE): the owner's set-up wizard never offers a coordinator grant for a live-flagged interviewer
  (coordinate_grantable_projects is []), under both stored-grant histories, beside an ordinary-agent control that is
  offered the project.
- s1-agent-self-test: decide() refuses CAP_AGENT_SELF to an ORDINARY credential of a flagged agent; the unflagged
  control is allowed (kills AGY1).
- s2-refresh-test: ONE authenticated principal's cached ``interviewer`` follows the live flag true -> false -> true
  through _refresh_authority (kills AGY2).
- s4-nonbool-test: creation refuses interviews = "true", 1, 0 and JSON null with 422; true is the control (kills AGY5).
"""
import unittest

import http_auth
import http_authority
import test_interviewer_674 as part1
import test_lane_nudge_carrier as carrier


class WizardTests(part1.InterviewerCase):
    def view(self, agent_id):
        answer = self.request('GET', '/v1/agents/%s' % agent_id, token=self.tokens['olive'])
        self.assertEqual(200, answer.status, answer.data)
        return answer.data['coordinate_grantable_projects']

    def test_the_wizard_never_offers_a_grant_for_a_live_interviewer(self):
        _secret, control = self.carrier('olive', 'Ordinary', scopes=('read', 'tasks'))
        self.assertEqual([self.project], self.view(control))                      # the control is offered it
        for granted_before_flag in (False, True):
            with self.subTest(grant_written_before_the_flag=granted_before_flag):
                _secret, agent_id = self.carrier('olive', 'Lead%d' % granted_before_flag, scopes=('read', 'tasks'))
                if granted_before_flag:
                    answer = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.project, agent_id),
                                          {}, token=self.tokens['olive'])
                    self.assertEqual(200, answer.status, answer.data)
                with self.service.store.lock:
                    self.service.state['agents'][agent_id]['interviews'] = True
                    self.service.store.save()
                self.assertIn(self.project, self.service.state['agents'][agent_id]['projects'])  # still stored
                self.assertEqual([], self.view(agent_id))
                refused = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.project, agent_id),
                                       {}, token=self.tokens['olive'])
                self.assertNotEqual(200, refused.status, refused.data)                # what the write side says
        self.assertEqual([self.project], self.view(control))


class AgentSelfTests(part1.InterviewerCase):
    def ask(self, secret):
        state = self.service.state
        credential_id = state['credential_tokens'][http_auth.token_hash(secret)]
        credential = state['credentials'][credential_id]
        return state, {'via': 'credential', 'user_id': credential['user_id'], 'credential_id': credential_id,
                       'project': None, 'capability': http_authority.CAP_AGENT_SELF}

    def test_an_ordinary_credential_of_a_flagged_agent_holds_no_agent_self(self):
        secret, agent_id = self.carrier('carl', 'Worker', scopes=('read', 'tasks'))
        state, ask = self.ask(secret)
        self.assertEqual({'role': 'agent'}, http_authority.decide(state, ask))           # unflagged: allowed
        with self.service.store.lock:
            self.service.state['agents'][agent_id]['interviews'] = True
            self.service.store.save()
        state, ask = self.ask(secret)
        with self.assertRaises(http_authority.AuthorityDenied) as refused:
            http_authority.decide(state, ask)
        self.assertEqual(403, refused.exception.status)


class RefreshTests(part1.InterviewerCase):
    def test_one_principals_cached_flag_follows_the_live_agent(self):
        secret, agent_id = self.carrier('carl', 'Worker', scopes=('read', 'tasks'))
        principal = self.service.authenticate(secret)
        self.assertIs(False, principal.interviewer)
        for flag in (True, False, True):
            with self.subTest(flag=flag), self.service.store.lock:
                self.service.state['agents'][agent_id]['interviews'] = flag
                self.service._refresh_authority(principal)
                self.assertIs(flag, principal.interviewer)


class NonBooleanFlagTests(part1.InterviewerCase):
    def test_only_a_json_boolean_makes_an_interviewer(self):
        self.assertEqual(201, self.interviewer(label='Control').status)            # the valid boolean
        for value in ('true', 1, 0, None):
            with self.subTest(interviews=value):
                answer = self.request('POST', '/v1/agents', {'name': 'Asker %r' % (value,), 'interviews': value},
                                      token=self.tokens['carl'])
                self.assertEqual(422, answer.status, answer.data)


for name in unittest.defaultTestLoader.getTestCaseNames(carrier.CarrierCase):
    for case in (WizardTests, AgentSelfTests, RefreshTests, NonBooleanFlagTests):
        if name not in vars(case):
            setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
