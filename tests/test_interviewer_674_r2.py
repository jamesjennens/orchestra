"""kittrial-5bb.674 S3 r2: the review of r1 (codexrev, review-674r1-codexrev.md e878dc0f; the coordinator, 00:57Z).

- MUST carrier-ignores-interviewer-flag: decide()'s CAP_NUDGE_CARRY branch and Service._carrier_agent check the LIVE
  interviewer flag before granting, including for an agent flagged after its nudges-only credential was issued.
- MUST stale-stored-grants-honoured: the coordinator and release grant READERS return no grant for a live-flagged agent,
  starting from a grant already in the store (a hand-edited record, and one written before the flag). Every standing
  check that reads them refuses: still_coordinates, the requirement editor, credential capabilities, the delegation
  coverage.
- SHOULD handler-never-ran: the route sweeps use .607's inert handler-entry tripwire, for both interviewer credential
  forms (a flagged agent's ordinary credential, and the per-interview fenced one), so a 403 from inside a handler can
  never count as the fence.
"""
import inspect
import unittest
from unittest import mock

import delegations
import http_auth
import http_authority
import http_service
import test_interviewer_674 as part1
import test_lane_nudge_carrier as carrier


class CarrierFlagTests(part1.InterviewerCase):
    def flagged_carrier(self, after_issue):
        if after_issue:
            secret, agent_id = self.carrier('carl', 'Carrier')          # an ordinary nudges-only carrier...
            with self.service.store.lock:
                self.service.state['agents'][agent_id]['interviews'] = True   # ...flagged afterwards (a hand edit)
                self.service.store.save()
        else:
            agent_id = self.made()
            secret, _credential = self.plant(agent_id, ['nudges'])
        return secret, agent_id

    def test_decide_refuses_the_carrier_capability_to_a_flagged_agent(self):
        for after_issue in (False, True):
            with self.subTest(flagged_after_issue=after_issue):
                secret, _agent_id = self.flagged_carrier(after_issue)
                state = self.service.state
                credential_id = state['credential_tokens'][http_auth.token_hash(secret)]
                credential = state['credentials'][credential_id]
                ask = {'via': 'credential', 'user_id': credential['user_id'], 'credential_id': credential_id,
                       'project': None, 'capability': http_authority.CAP_NUDGE_CARRY}
                with self.assertRaises(http_authority.AuthorityDenied) as refused:
                    http_authority.decide(state, ask)
                self.assertEqual(403, refused.exception.status)

    def test_the_carrier_service_check_refuses_a_flagged_agent(self):
        for after_issue in (False, True):
            with self.subTest(flagged_after_issue=after_issue):
                secret, _agent_id = self.flagged_carrier(after_issue)
                principal = self.service.authenticate(secret)
                with self.service.store.lock, self.assertRaises(http_auth.HttpError) as refused:
                    self.service._carrier_agent(principal)
                self.assertEqual(403, refused.exception.status)


class StaleGrantTests(part1.InterviewerCase):
    def stored_grants(self, before_flag):
        """An agent of olive's with a coordinator and a release grant on record in self.project."""
        if before_flag:
            _secret, agent_id = self.carrier('olive', 'Lead', scopes=('read', 'tasks'))
            for kind in ('coordinator', 'release'):
                answer = self.request('PUT', '/v1/projects/%s/agents/%s/%s' % (self.project, agent_id, kind), {},
                                      token=self.tokens['olive'])
                self.assertEqual(200, answer.status, answer.data)
            with self.service.store.lock:
                self.service.state['agents'][agent_id]['interviews'] = True       # flagged afterwards
                self.service.store.save()
        else:
            agent_id = self.made('olive')
            with self.service.store.lock:                                         # a hand-edited record
                state = self.service.state
                state['agents'][agent_id]['projects'] = [self.project]
                stamp = {'granted_by': self.ids['olive'], 'granted_at': '2026-12-07T00:00:00Z'}
                state.setdefault('coordinator_grants', {}).setdefault(self.project, {})[agent_id] = dict(stamp)
                state.setdefault('release_grants', {}).setdefault(self.project, {})[agent_id] = dict(stamp)
                self.service.store.save()
        return agent_id

    def test_the_readers_and_every_standing_check_refuse(self):
        for before_flag in (True, False):
            with self.subTest(grant_written_before_the_flag=before_flag):
                agent_id = self.stored_grants(before_flag)
                state = self.service.state
                self.assertIsNotNone(state['coordinator_grants'][self.project].get(agent_id))     # it IS stored
                self.assertIsNotNone(state['release_grants'][self.project].get(agent_id))         # so is this (r3 n1)
                self.assertIsNone(http_authority.coordinator_grant(state, self.project, agent_id))
                self.assertIsNone(http_authority.release_grant(state, self.project, agent_id))
                requested_by = {'kind': 'agent', 'user_id': self.ids['olive'], 'agent_id': agent_id}
                self.assertFalse(http_authority.still_coordinates(state, requested_by, self.project))
                covered = {row['agent']: row for row in delegations.coverage(state, self.project, [])}
                self.assertFalse(covered[agent_id]['grant_in_effect'])
                secret, credential_id = self.plant(agent_id, ['read', 'tasks'])
                credential = state['credentials'][credential_id]
                with self.assertRaises(http_authority.AuthorityDenied) as editor:              # r3 n1
                    http_authority.requirement_editor(state, self.project, {
                        'via': 'credential', 'user_id': credential['user_id'], 'credential_id': credential_id})
                self.assertEqual(403, editor.exception.status)
                clocks = {}                       # the .651 clock arguments, where this base has them
                if 'now' in inspect.signature(http_authority.credential_capabilities).parameters:
                    clocks = {'now': self.service._expiry_now(), 'raw_now': self.service._raw_now()}
                self.assertEqual(frozenset(), http_authority.credential_capabilities(
                    state, credential, state['users'][credential['user_id']], self.project, **clocks))


class HandlerNeverRanTests(part1.InterviewerCase):
    def sweep(self, secret):
        handler = http_service.ApiHandler
        reached = []

        def tripwire(name):
            def reached_route(_self, _ctx):
                reached.append(name)
                raise RuntimeError('an interviewer credential reached %s' % name)
            return reached_route
        refused, open_routes = 0, []
        for verb, pattern, name, anonymous, _csrf in http_service.ROUTES:
            if anonymous:
                continue
            with self.subTest(route=name), mock.patch.object(handler, name, tripwire(name)):
                answer = self.request(verb, carrier.fill(pattern), {} if verb != 'GET' else None, token=secret)
                refused += 1
                if answer.status not in (401, 403):
                    open_routes.append((name, answer.status))
        self.assertGreater(refused, 100)
        self.assertEqual([], open_routes)
        self.assertEqual([], reached)

    def test_a_flagged_agents_ordinary_credential_never_enters_a_handler(self):
        agent_id = self.made()
        self.sweep(self.plant(agent_id, ['read', 'tasks'])[0])

    def test_the_fenced_interview_credential_never_enters_a_handler(self):
        agent_id = self.made()
        self.sweep(self.plant(agent_id, [part1.INTERVIEW], interview_id='int_0000000000000001')[0])


for name in unittest.defaultTestLoader.getTestCaseNames(carrier.CarrierCase):
    for case in (CarrierFlagTests, StaleGrantTests, HandlerNeverRanTests):
        if name not in vars(case):
            setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
