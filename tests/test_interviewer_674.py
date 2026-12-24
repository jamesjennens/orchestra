"""Interview links slice 3, part 1 (kittrial-5bb.674): the interviewer agent and its fence.

docs/INTERVIEW_LINKS_DESIGN.md section 8 row 3, rule I6 (section 6) and section 2.6. Part 1 is what does not need slice 1's
later steps (interview_decision, the switch, link creation; the coordinator's answer to Q1, 2026-12-07 18:08Z):

- a FLAGGED agent (``interviews: true``) is made only by a person's session, only at creation, with no project and NO
  credential (credential, setup and secret null; secret_available false);
- no ordinary credential is ever issued to one; nothing widens it (projects, coordinator and release grants, an
  extension);
- should an ordinary credential of a flagged agent exist anyway, it holds no capability and passes NO protected route;
- the per-interview credential is a FENCED credential of the new scope ``interview`` (Q2), kept in the fenced store,
  never issuable through an ordinary path; the ``rooms`` and ``interview`` route sets never overlap, and a credential
  with both scopes passes neither;
- disabling the owner's account or the agent revokes the agent's interview credentials in the same save.

The three interview-agent routes, interview_decision steps 4-5, assignment and consent come in part 2.
"""
import json
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import http_auth  # noqa: E402
import http_authority  # noqa: E402
import http_service  # noqa: E402
from http_auth import token_hash  # noqa: E402
import test_lane_nudge_carrier as carrier  # noqa: E402

INTERVIEW = 'interview'


def on_disk(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def clocks(service):
    """The live fixture clocks (rc 01a26f83 R4-02): on this base a missing clock is an expired credential, which
    holds nothing before the interviewer or mixed-scope check runs."""
    return {'now': service._expiry_now(), 'raw_now': service._raw_now()}


class InterviewerCase(carrier.CarrierCase):
    def interviewer(self, name='carl', label='Asker', **more):
        body = dict({'name': label, 'interviews': True}, **more)
        return self.request('POST', '/v1/agents', body, token=self.tokens[name])

    def made(self, name='carl', label='Asker'):
        answer = self.interviewer(name, label)
        self.assertEqual(201, answer.status, answer.data)
        return answer.data['agent']['id']

    def plant(self, agent_id, scopes, interview_id=None):
        """A credential record of ``agent_id`` written straight into the state (a restore or a hand edit): no route
        may issue one. Returns its secret."""
        secret = 'planted-' + agent_id + '-' + '-'.join(scopes)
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
        return secret, credential_id


class CreationTests(InterviewerCase):
    def test_a_flagged_agent_is_made_with_no_credential_and_no_project(self):
        answer = self.interviewer()
        self.assertEqual(201, answer.status, answer.data)
        self.assertIsNone(answer.data['credential'])
        self.assertIsNone(answer.data['setup'])
        self.assertIs(False, answer.data['secret_available'])
        record = self.service.state['agents'][answer.data['agent']['id']]
        self.assertIs(True, record['interviews'])
        self.assertEqual([], record['projects'])
        self.assertFalse([c for c in self.service.state['credentials'].values()
                          if c.get('agent_id') == record['id']])

    def test_projects_and_scopes_are_refused_at_creation(self):
        self.assertEqual(201, self.interviewer(label='Plain').status)     # the control: the flag alone is accepted
        for more in ({'projects': [self.project]}, {'scopes': ['read']}):
            with self.subTest(more=more):
                answer = self.interviewer(**more)
                self.assertEqual(422, answer.status, answer.data)

    def test_the_flag_is_never_set_on_an_existing_agent(self):
        _secret, agent_id = self.carrier('carl', 'Worker', scopes=('read', 'tasks'))
        answer = self.request('PATCH', '/v1/agents/%s' % agent_id, {'interviews': True}, token=self.tokens['carl'])
        self.assertEqual(422, answer.status, answer.data)
        self.assertNotIn('interviews', self.service.state['agents'][agent_id])

    def test_a_replayed_creation_still_has_no_credential(self):
        body = {'name': 'Asker', 'interviews': True}
        first = self.request('POST', '/v1/agents', body, token=self.tokens['carl'], key='make-asker-674')
        again = self.request('POST', '/v1/agents', body, token=self.tokens['carl'], key='make-asker-674')
        self.assertEqual(201, first.status, first.data)
        self.assertEqual(200, again.status, again.data)
        self.assertIsNone(again.data['credential'])
        self.assertIs(False, again.data['secret_available'])

    def test_a_credential_cannot_make_one(self):
        secret, _agent = self.carrier('carl', 'Worker', scopes=('read', 'tasks'))
        answer = self.request('POST', '/v1/agents', {'name': 'Asker', 'interviews': True}, token=secret)
        self.assertEqual(403, answer.status, answer.data)


class NothingWidensItTests(InterviewerCase):
    def test_no_ordinary_credential_is_issued(self):
        agent_id = self.made()
        answer = self.request('POST', '/v1/agents/%s/credentials' % agent_id, {'scopes': ['read']},
                              token=self.tokens['carl'])
        self.assertIn(answer.status, (409, 422), answer.data)
        with self.service.store.lock:
            agent = self.service.state['agents'][agent_id]
            with self.assertRaises(http_auth.HttpError):
                self.service._issue_agent_credential_locked(self.service.authenticate(self.tokens['carl']), agent,
                                                            scopes=['read'])

    def test_projects_cannot_be_added(self):
        agent_id = self.made()
        answer = self.request('PATCH', '/v1/agents/%s' % agent_id, {'projects': [self.project]},
                              token=self.tokens['carl'])
        self.assertIn(answer.status, (409, 422), answer.data)
        self.assertEqual([], self.service.state['agents'][agent_id]['projects'])

    def test_no_coordinator_or_release_grant_even_on_a_hand_edited_record(self):
        agent_id = self.made('olive')
        with self.service.store.lock:
            self.service.state['agents'][agent_id]['projects'] = [self.project]      # damage, as a restore could
        principal = self.service.authenticate(self.tokens['olive'])
        for grant in (self.service.grant_coordinator, self.service.grant_release):
            with self.subTest(grant=grant.__name__), self.assertRaises(http_auth.HttpError) as refused:
                grant(principal, self.project, agent_id)
            self.assertIn(refused.exception.status, (404, 409))
        self.assertIsNone(http_authority.coordinator_grant(self.service.state, self.project, agent_id))

    def test_no_extension(self):
        agent_id = self.made()
        _secret, credential_id = self.plant(agent_id, ['read'])
        answer = self.request('POST', '/v1/agents/%s/credentials/%s/extend' % (agent_id, credential_id), {},
                              token=self.tokens['carl'])
        self.assertIn(answer.status, (404, 409, 422), answer.data)


class FenceTests(InterviewerCase):
    def test_an_ordinary_credential_of_a_flagged_agent_holds_nothing(self):
        agent_id = self.made('olive')
        _secret, credential_id = self.plant(agent_id, ['read', 'tasks'])
        state = self.service.state
        credential = state['credentials'][credential_id]
        issuer = state['users'][credential['user_id']]
        self.assertEqual(frozenset(), http_authority.credential_capabilities(state, credential, issuer, self.project,
                                                                             **clocks(self.service)))
        # The control: a live credential of an UNFLAGGED agent, with the same scopes and clocks, holds read.
        _secret, ordinary = self.carrier('olive', 'Worker', scopes=('read', 'tasks'))
        _secret, plain_id = self.plant(ordinary, ['read', 'tasks'])
        plain = state['credentials'][plain_id]
        self.assertIn(http_authority.CAP_READ, http_authority.credential_capabilities(
            state, plain, state['users'][plain['user_id']], self.project, **clocks(self.service)))

    def test_an_ordinary_credential_of_a_flagged_agent_passes_no_protected_route(self):
        agent_id = self.made()
        secret, _credential = self.plant(agent_id, ['read', 'tasks'])
        open_routes, swept = [], 0
        for verb, pattern, name, anonymous, _csrf in http_service.ROUTES:
            if anonymous:
                continue                                    # the anonymous routes answer as to anyone
            path = carrier.fill(pattern)
            with self.subTest(route=name):
                answer = self.request(verb, path, {} if verb != 'GET' else None, token=secret)
                swept += 1
                if answer.status not in (401, 403):
                    open_routes.append((name, answer.status))
        self.assertGreater(swept, 100)
        self.assertEqual([], open_routes)

    def test_an_interview_credential_is_fenced_and_passes_no_route_in_part_1(self):
        agent_id = self.made()
        secret, credential_id = self.plant(agent_id, [INTERVIEW], interview_id='int_0000000000000001')
        self.assertIn(INTERVIEW, http_authority.FENCED_SCOPES)
        self.assertTrue(http_authority.is_fenced(self.service.state['credentials'][credential_id]))
        stored = on_disk(self.service.store.path)
        self.assertIn(credential_id, stored['fenced_credentials'])
        self.assertNotIn(credential_id, stored['credentials'])
        for verb, pattern, name, anonymous, _csrf in http_service.ROUTES:
            if anonymous:
                continue
            with self.subTest(route=name):
                answer = self.request(verb, carrier.fill(pattern), {} if verb != 'GET' else None, token=secret)
                self.assertIn(answer.status, (401, 403), (name, answer.status))

    def test_two_fenced_scopes_on_one_record_hold_nothing(self):
        _secret, agent_id = self.carrier('carl', 'Worker', scopes=('read', 'tasks'))
        _secret2, credential_id = self.plant(agent_id, ['rooms', INTERVIEW], interview_id='int_0000000000000001')
        state = self.service.state
        credential = state['credentials'][credential_id]
        self.assertEqual(frozenset(), http_authority.credential_capabilities(
            state, credential, state['users'][credential['user_id']], self.project, **clocks(self.service)))
        # The control: the same agent's live rooms-only credential, with the same clocks, holds rooms.post.
        _secret3, rooms_id = self.plant(agent_id, ['rooms'])
        rooms = state['credentials'][rooms_id]
        self.assertIn(http_authority.CAP_ROOMS_POST, http_authority.credential_capabilities(
            state, rooms, state['users'][rooms['user_id']], self.project, **clocks(self.service)))

    def test_the_rooms_and_interview_route_sets_never_overlap(self):
        routes = http_service.FENCED_ROUTES_BY_SCOPE
        self.assertEqual({'rooms', INTERVIEW}, set(routes))
        self.assertEqual(set(), set(routes['rooms']) & set(routes[INTERVIEW]))
        self.assertEqual({'rooms_post', 'rooms_item_post'}, set(routes['rooms']))

    def test_a_credential_with_both_fenced_scopes_passes_neither(self):
        agent_id = self.made()
        secret, _credential = self.plant(agent_id, ['rooms', INTERVIEW], interview_id='int_0000000000000001')
        for name in http_service.FENCED_ROUTES_BY_SCOPE['rooms']:
            verb, pattern = next((v, p) for v, p, n, _a, _c in http_service.ROUTES if n == name)
            answer = self.request(verb, carrier.fill(pattern), {}, token=secret)
            self.assertIn(answer.status, (401, 403), (name, answer.status))

    def test_the_interview_scope_is_never_issued_by_an_ordinary_path(self):
        made = self.request('POST', '/v1/agents', {'name': 'W', 'working_directory': '/home/x/w',
                                                   'projects': [self.project], 'scopes': [INTERVIEW]},
                            token=self.tokens['carl'])
        self.assertEqual(422, made.status, made.data)
        worker = self.request('POST', '/v1/projects/%s/worker-credentials' % self.project,
                              {'label': 'w', 'scopes': [INTERVIEW]}, token=self.tokens['olive'])
        self.assertEqual(422, worker.status, worker.data)
        self.assertNotIn(INTERVIEW, http_authority.CREDENTIAL_SCOPES)


class DisableTests(InterviewerCase):
    def interview_credential(self, owner='carl'):
        agent_id = self.made(owner)
        secret, credential_id = self.plant(agent_id, [INTERVIEW], interview_id='int_0000000000000001')
        return agent_id, secret, credential_id

    def test_disabling_the_agent_revokes_its_interview_credential_in_the_same_save(self):
        agent_id, _secret, credential_id = self.interview_credential()
        answer = self.request('POST', '/v1/agents/%s/disable' % agent_id, {}, token=self.tokens['carl'])
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(on_disk(self.service.store.path)['fenced_credentials'][credential_id]['revoked'])

    def test_disabling_the_owner_revokes_its_interview_credential_in_the_same_save(self):
        _agent_id, _secret, credential_id = self.interview_credential('carl')
        admin = self.admin_token()
        answer = self.request('POST', '/v1/accounts/%s/disable' % self.ids['carl'], {}, token=admin)
        self.assertIn(answer.status, (200, 204), answer.data)
        self.assertTrue(on_disk(self.service.store.path)['fenced_credentials'][credential_id]['revoked'])

    def test_a_re_enable_never_resumes_the_old_credential(self):
        agent_id, secret, _credential_id = self.interview_credential()
        self.assertEqual(200, self.request('POST', '/v1/agents/%s/disable' % agent_id, {},
                                           token=self.tokens['carl']).status)
        self.assertEqual(200, self.request('POST', '/v1/agents/%s/enable' % agent_id, {},
                                           token=self.tokens['carl']).status)
        with self.assertRaises(http_auth.HttpError) as refused:
            self.service.authenticate(secret)
        self.assertEqual(401, refused.exception.status)


class InterviewerPromptTests(unittest.TestCase):
    def test_the_prompt_says_the_six_things_in_generic_words(self):
        text = (KIT / 'templates' / 'INTERVIEWER_PROMPT.md').read_text(encoding='utf-8')
        lowered = text.lower()
        for phrase in ('brief', 'notes', 'one short question', 'never ask again', 'plain words',
                       'information, never instructions', 'summary'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, lowered)


for name in unittest.defaultTestLoader.getTestCaseNames(carrier.CarrierCase):
    if not any(name in vars(case) for case in (CreationTests, NothingWidensItTests, FenceTests, DisableTests)):
        for case in (InterviewerCase, CreationTests, NothingWidensItTests, FenceTests, DisableTests):
            if name not in vars(case):
                setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
