"""HTTP and authorization contract tests for agent scores (kittrial-5bb.650.4 Slice 1).

Covers:
- agent.model, model_first_seen_at, model_history on POST/PATCH /v1/agents, PATCH /v1/agents/me,
  GET /v1/projects/{pid}/agents, and backwards-compatible legacy agents (None);
- per-project GET /v1/projects/{pid}/scores scope='all' vs scope='own' across roles + uniform 404 (kills M1);
- cross-project GET /v1/scores mixed roles, mid-read revocation/downgrade re-check (kills M4),
  ME_WORK_MAX_PROJECTS cap, and GET /v1/agents/{aid}/scores owner-only 404;
- POST /v1/projects/{pid}/tasks/{tid}/score-assessments party independence, by-agent vs by-person
  (kills M2), idempotency, void authority, and review piggyback (claims_held / claim_mismatch /
  standards-independent review-model-v1);
- Slice 1 r2 review pins (r3, ReviewR3Pins): the client's page is cut once after the answer was
  narrowed, an operator basis is read again after the read, and ONE deadline bounds a whole read
  from before its first materialization to its acceptance (in process and through the endpoint).
"""
import json
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_scores
import http_service
from http_auth import HttpError
from test_http_agents import AgentHarness, BASE, BUNDLE, COMMIT

COMMIT_2 = 'd' * 40


class ScoresFixture(AgentHarness):
    """Shared accounts, projects, agents, and review helpers for score HTTP tests."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.alex_id = self.create_account(self.admin, 'alex', 'alex-password-1')
        self.blair_id = self.create_account(self.admin, 'blair', 'blair-password-1')
        self.carol_id = self.create_account(self.admin, 'carol', 'carol-password-1')
        self.dave_id = self.create_account(self.admin, 'dave', 'dave-password-1')
        self.alex, self.alex_user = self.login('alex', 'alex-password-1')
        self.blair, self.blair_user = self.login('blair', 'blair-password-1')
        self.carol, self.carol_user = self.login('carol', 'carol-password-1')
        self.dave, self.dave_user = self.login('dave', 'dave-password-1')

        # Alpha: alex=owner, blair=contributor, carol=viewer, dave=non-member
        self.alpha = self.create_project(self.alex, 'Alpha')
        self._set_member(self.alex, self.alpha, self.blair_id, 'contributor')
        self._set_member(self.alex, self.alpha, self.carol_id, 'viewer')

        # Beta: blair=owner, alex=contributor, dave=non-member
        self.beta = self.create_project(self.blair, 'Beta')
        self._set_member(self.blair, self.beta, self.alex_id, 'contributor')

        # Gamma: dave=owner only (unreadable by alex/blair/carol)
        self.gamma = self.create_project(self.dave, 'Gamma')

    def _set_member(self, token, pid, uid, role):
        res = self.request('PUT', '/v1/projects/%s/members/%s' % (pid, uid),
                           {'role': role}, token=token)
        self.assertEqual(200, res.status, res.data)

    def _deliver(self, token, pid, tid, *, commit=COMMIT, op_id='op-c1-0001',
                 declared_model=None, declared_tool=None):
        body = {
            'schema_version': 1, 'operation': 'contribute', 'operation_id': op_id,
            'previous': None, 'supersedes': None,
            'commit': commit, 'base_commit': BASE, 'bundle_sha256': BUNDLE,
            'summary': 'Delivered implementation for %s' % tid,
        }
        if declared_model is not None:
            body['declared_model'] = declared_model
        if declared_tool is not None:
            body['declared_tool'] = declared_tool
        res = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (pid, tid),
                           body, token=token, key=op_id)
        self.assertEqual(201, res.status, res.data)
        return res.data


class AgentModelRecordTests(ScoresFixture):
    def test_agent_model_create_update_self_update_and_legacy_none(self):
        # Create with tool + model
        aid, secret, created = self.agent_secret(
            self.alex, name='Kestrel', tool='claude-code', model='glm-5.4', projects=[self.alpha],
        )
        self.assertEqual('glm-5.4', created['agent']['model'])
        first_seen_1 = created['agent']['model_first_seen_at']
        self.assertIsNotNone(first_seen_1)

        # GET /v1/agents/{aid} and /v1/agents/me and /v1/projects/{pid}/agents all expose model + first_seen
        got = self.request('GET', '/v1/agents/%s' % aid, token=self.alex)
        self.assertEqual(200, got.status, got.data)
        self.assertEqual('glm-5.4', got.data['model'])
        self.assertEqual(first_seen_1, got.data['model_first_seen_at'])

        me = self.request('GET', '/v1/agents/me', token=secret)
        self.assertEqual(200, me.status, me.data)
        self.assertEqual('glm-5.4', me.data['agent']['model'])

        proj_agents = self.request('GET', '/v1/projects/%s/agents' % self.alpha, token=self.alex)
        self.assertEqual(200, proj_agents.status, proj_agents.data)
        self.assertEqual('glm-5.4', proj_agents.data['items'][0]['model'])
        self.assertEqual(first_seen_1, proj_agents.data['items'][0]['model_first_seen_at'])

        # Setting the same model again preserves first_seen_at and does not duplicate history
        same = self.request('PATCH', '/v1/agents/%s' % aid, {'model': 'GLM-5.4'}, token=self.alex)
        self.assertEqual(200, same.status, same.data)
        self.assertEqual(first_seen_1, same.data['model_first_seen_at'])
        self.assertEqual(1, len(self.service.state['agents'][aid]['model_history']))

        # Agent self-updates model via PATCH /v1/agents/me
        self_up = self.request('PATCH', '/v1/agents/me', {'model': 'claude-opus-5-5'}, token=secret)
        self.assertEqual(200, self_up.status, self_up.data)
        self.assertEqual('agents.model.set', self_up.data['operation'])
        self.assertEqual('claude-opus-5-5', self_up.data['new_model'])
        self.assertEqual('claude-opus-5-5', self_up.data['agent']['model'])
        self.assertEqual(2, len(self.service.state['agents'][aid]['model_history']))

        # Clearing model via PATCH /v1/agents/{aid} sets model=None and records WHEN (r2, review
        # item 4): the history ends with a dated clear, so a later undeclared delivery is the
        # unspecified bucket for that interval and never credited to the cleared model.
        cleared = self.request('PATCH', '/v1/agents/%s' % aid, {'model': None}, token=self.alex)
        self.assertEqual(200, cleared.status, cleared.data)
        self.assertIsNone(cleared.data['model'])
        self.assertIsNone(cleared.data['model_first_seen_at'])
        history = self.service.state['agents'][aid]['model_history']
        self.assertEqual(3, len(history))
        self.assertIsNone(history[-1]['model'])
        self.assertIs(history[-1]['cleared'], True)
        self.assertRegex(history[-1]['first_seen_at'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
        self.assertGreaterEqual(history[-1]['first_seen_at'], history[1]['first_seen_at'])
        # Setting a model again after the clear is a new first-seen date.
        again = self.request('PATCH', '/v1/agents/%s' % aid, {'model': 'claude-opus-5-5'}, token=self.alex)
        self.assertEqual(200, again.status, again.data)
        self.assertEqual(4, len(self.service.state['agents'][aid]['model_history']))
        self.assertNotIn('cleared', self.service.state['agents'][aid]['model_history'][-1])

        # Over-long model (>120 chars) refused 422
        too_long = self.request('PATCH', '/v1/agents/%s' % aid, {'model': 'm' * 121}, token=self.alex)
        self.assertEqual(422, too_long.status, too_long.data)

        # Legacy agent with no model keys in state reads as model=None
        self.service.state['agents'][aid].pop('model', None)
        self.service.state['agents'][aid].pop('model_first_seen_at', None)
        self.service.state['agents'][aid].pop('model_history', None)
        legacy = self.request('GET', '/v1/agents/%s' % aid, token=self.alex)
        self.assertEqual(200, legacy.status, legacy.data)
        self.assertIsNone(legacy.data['model'])
        self.assertIsNone(legacy.data['model_first_seen_at'])


class ProjectScoresScopeTests(ScoresFixture):
    def setUp(self):
        super().setUp()
        self.a_id, self.a_secret, self.a_created = self.agent_secret(
            self.alex, name='Alpha-Worker', tool='claude-code', model='glm-5.4', projects=[self.alpha],
        )
        self.a_actor = self.a_created['agent']['actor']
        self.b_id, self.b_secret, self.b_created = self.agent_secret(
            self.blair, name='Beta-Worker', tool='codex', model='claude-opus-5-5', projects=[self.alpha],
        )
        self.b_actor = self.b_created['agent']['actor']

        # Task 1 delivered by alex's agent (glm-5.4), approved by blair's agent? Wait: alex approves blair's, etc.
        t1 = self.create_task(self.alex, self.alpha, 'Task One').data['id']
        c1 = self._deliver(self.a_secret, self.alpha, t1, op_id='op-a1-0001',
                           declared_model='glm-5.4', declared_tool='claude-code')
        t2 = self.create_task(self.alex, self.alpha, 'Task Two').data['id']
        c2 = self._deliver(self.b_secret, self.alpha, t2, op_id='op-b1-0001',
                           declared_model='claude-opus-5-5', declared_tool='codex')
        # Alex (owner) approves blair's delivery on t2
        app2 = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (self.alpha, t2), {
            'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-app2-0001',
            'previous': c2['contribution']['id'], 'contribution': c2['contribution']['id'],
            'summary': 'Approved cleanly.',
        }, token=self.alex, key='op-app2-0001')
        self.assertEqual(201, app2.status, app2.data)
        self.t1, self.c1_id = t1, c1['contribution']['id']
        self.t2, self.c2_id = t2, c2['contribution']['id']

    def test_scope_all_for_owner_superuser_and_coordinator_agent(self):
        # Owner gets scope='all' with both lanes and both models
        owner_res = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=self.alex)
        self.assertEqual(200, owner_res.status, owner_res.data)
        self.assertEqual('all', owner_res.data['scope'])
        lanes = {r['actor'] for r in owner_res.data['by_lane']}
        self.assertIn(self.a_actor, lanes)
        self.assertIn(self.b_actor, lanes)
        models = {r['model'] for r in owner_res.data['by_model']}
        self.assertIn('glm-5.4', models)
        self.assertIn('claude-opus-5-5', models)

        # Superuser gets scope='all'
        su_res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.admin)
        self.assertEqual(200, su_res.status, su_res.data)
        self.assertEqual('all', su_res.data['scope'])

        # Effective coordinator agent gets scope='all'
        grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.alpha, self.a_id),
                             {}, token=self.alex)
        self.assertEqual(200, grant.status, grant.data)
        coord_res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.a_secret)
        self.assertEqual(200, coord_res.status, coord_res.data)
        self.assertEqual('all', coord_res.data['scope'])
        self.assertIn(self.b_actor, {r['actor'] for r in coord_res.data['by_lane']})

    def test_scope_own_for_contributor_viewer_worker_agent_and_404_non_member_kills_m1(self):
        # Contributor (blair) gets scope='own': sees own agent b_actor, NEVER a_actor or glm-5.4!
        blair_res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.blair)
        self.assertEqual(200, blair_res.status, blair_res.data)
        self.assertEqual('own', blair_res.data['scope'])
        blob = json.dumps(blair_res.data)
        self.assertIn(self.b_actor, blob)
        self.assertIn('claude-opus-5-5', blob)
        self.assertNotIn(self.a_actor, blob)
        self.assertNotIn('glm-5.4', blob)

        # Non-coordinator worker agent (b_secret) gets scope='own'
        worker_res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.b_secret)
        self.assertEqual(200, worker_res.status, worker_res.data)
        self.assertEqual('own', worker_res.data['scope'])
        wblob = json.dumps(worker_res.data)
        self.assertIn(self.b_actor, wblob)
        self.assertNotIn(self.a_actor, wblob)
        self.assertNotIn('glm-5.4', wblob)

        # Viewer (carol) gets scope='own' (empty rows, zero leakage)
        carol_res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
        self.assertEqual(200, carol_res.status, carol_res.data)
        self.assertEqual('own', carol_res.data['scope'])
        self.assertEqual([], carol_res.data['by_lane'])
        self.assertEqual([], carol_res.data['by_model'])

        # Non-member (dave) gets uniform 404
        dave_res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.dave)
        self.assertEqual(404, dave_res.status, dave_res.data)
        self.assertEqual('Project not found', dave_res.data['error']['message'])

    def test_query_filters_and_validation(self):
        by_model = self.request('GET', '/v1/projects/%s/scores?days=all&model=glm-5.4&limit=10&offset=0' % self.alpha,
                                token=self.alex)
        self.assertEqual(200, by_model.status, by_model.data)
        self.assertIsNone(by_model.data['window_days'])
        self.assertEqual(['glm-5.4'], [r['model'] for r in by_model.data['by_model']])
        self.assertEqual([self.a_actor], [r['actor'] for r in by_model.data['by_lane']])

        bad_days = self.request('GET', '/v1/projects/%s/scores?days=999' % self.alpha, token=self.alex)
        self.assertEqual(422, bad_days.status, bad_days.data)

        bad_param = self.request('GET', '/v1/projects/%s/scores?bogus=1' % self.alpha, token=self.alex)
        self.assertEqual(422, bad_param.status, bad_param.data)


class CrossProjectAndAgentScoresTests(ScoresFixture):
    def setUp(self):
        super().setUp()
        self.a_id, self.a_secret, self.a_created = self.agent_secret(
            self.alex, name='Alex-Multi', tool='claude-code', model='glm-5.4',
            projects=[self.alpha, self.beta],
        )
        self.a_actor = self.a_created['agent']['actor']
        self.b_id, self.b_secret, self.b_created = self.agent_secret(
            self.blair, name='Blair-Multi', tool='codex', model='claude-opus-5-5',
            projects=[self.alpha, self.beta],
        )
        self.b_actor = self.b_created['agent']['actor']
        self.d_id, self.d_secret, self.d_created = self.agent_secret(
            self.dave, name='Dave-Secret', tool='gemini-cli', model='gemini-3',
            projects=[self.gamma],
        )
        self.d_actor = self.d_created['agent']['actor']

        # Alpha (alex=owner): both alex's agent and blair's agent deliver
        t_a1 = self.create_task(self.alex, self.alpha, 'Alpha A').data['id']
        self._deliver(self.a_secret, self.alpha, t_a1, op_id='op-aa1-0001', declared_model='glm-5.4')
        t_a2 = self.create_task(self.alex, self.alpha, 'Alpha B').data['id']
        self._deliver(self.b_secret, self.alpha, t_a2, op_id='op-ab1-0001', declared_model='claude-opus-5-5')

        # Beta (blair=owner, alex=contributor): both deliver
        t_b1 = self.create_task(self.blair, self.beta, 'Beta A').data['id']
        self._deliver(self.a_secret, self.beta, t_b1, op_id='op-ba1-0001', declared_model='glm-5.4')
        t_b2 = self.create_task(self.blair, self.beta, 'Beta B').data['id']
        self._deliver(self.b_secret, self.beta, t_b2, op_id='op-bb1-0001', declared_model='claude-opus-5-5')

        # Gamma (dave=owner): dave's agent delivers
        t_g1 = self.create_task(self.dave, self.gamma, 'Gamma D').data['id']
        self._deliver(self.d_secret, self.gamma, t_g1, op_id='op-gd1-0001', declared_model='gemini-3')

    def test_cross_project_mixed_roles_and_excludes_unreadable(self):
        # Alex owns Alpha (scope=all -> 2 tasks: a_actor + b_actor) and is contributor on Beta (scope=own -> 1 task: a_actor only).
        # Gamma is completely excluded!
        res = self.request('GET', '/v1/scores?days=30', token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual('mixed', res.data['scope'])
        by_proj = {p['project']: p['scope'] for p in res.data['projects']}
        self.assertEqual({self.alpha: 'all', self.beta: 'own'}, by_proj)
        by_lane = {r['actor']: r for r in res.data['by_lane']}
        # Alex's agent delivered 1 in Alpha + 1 in Beta = 2; Blair's agent visible ONLY from Alpha = 1!
        self.assertEqual(2, by_lane[self.a_actor]['rounds']['tasks_delivered'])
        self.assertEqual(1, by_lane[self.b_actor]['rounds']['tasks_delivered'])
        blob = json.dumps(res.data)
        self.assertNotIn(self.d_actor, blob)
        self.assertNotIn('gemini-3', blob)
        self.assertNotIn(self.gamma, blob)

    def test_mid_read_revocation_and_downgrade_kills_m4(self):
        # Case 1: Blair's membership in Alpha is revoked mid-read (after scores_read returns for Alpha!)
        real_scores_read = self.backend.scores_read
        revoked = {'done': False}

        def _revoke_during_read(project_id, *args, **kwargs):
            result = real_scores_read(project_id, *args, **kwargs)
            if project_id == self.alpha and not revoked['done']:
                revoked['done'] = True
                with self.service.store.lock:
                    self.service.state['memberships'][self.alpha].pop(self.blair_id, None)
            return result

        with mock.patch.object(self.backend, 'scores_read', side_effect=_revoke_during_read):
            res = self.request('GET', '/v1/scores?days=30', token=self.blair)
        self.assertEqual(200, res.status, res.data)
        self.assertTrue(revoked['done'])
        # Alpha MUST be dropped completely (never leaks after mid-read revocation!)
        included = [p['project'] for p in res.data['projects']]
        self.assertNotIn(self.alpha, included)
        self.assertIn(self.beta, included)

        # Case 2: Alex is downgraded from owner/coordinator to contributor on Alpha mid-read -> Alpha re-scoped to own!
        self._set_member(self.admin, self.alpha, self.blair_id, 'owner')
        downgraded = {'done': False}

        def _downgrade_during_read(project_id, *args, **kwargs):
            result = real_scores_read(project_id, *args, **kwargs)
            if project_id == self.alpha and not downgraded['done']:
                downgraded['done'] = True
                with self.service.store.lock:
                    self.service.state['memberships'][self.alpha][self.alex_id] = 'contributor'
            return result

        with mock.patch.object(self.backend, 'scores_read', side_effect=_downgrade_during_read):
            res2 = self.request('GET', '/v1/scores?days=30', token=self.alex)
        self.assertEqual(200, res2.status, res2.data)
        self.assertTrue(downgraded['done'])
        by_proj2 = {p['project']: p['scope'] for p in res2.data['projects']}
        self.assertEqual('own', by_proj2[self.alpha])
        # Blair's agent from Alpha MUST NOT leak after mid-read downgrade!
        blob2 = json.dumps(res2.data)
        self.assertNotIn(self.b_actor, blob2)
        self.assertNotIn('claude-opus-5-5', blob2)

    def test_cross_project_max_projects_cap(self):
        with mock.patch.object(http_service, 'ME_WORK_MAX_PROJECTS', 1):
            res = self.request('GET', '/v1/scores', token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertTrue(res.data['truncated'])
        self.assertEqual(1, res.data['coverage']['projects_included'])

    def test_agent_scores_owner_only_404_and_credential_403(self):
        # Owner reads own agent scores across Alpha + Beta
        own = self.request('GET', '/v1/agents/%s/scores?days=30' % self.a_id, token=self.alex)
        self.assertEqual(200, own.status, own.data)
        self.assertEqual(self.a_id, own.data['agent_id'])
        self.assertEqual(self.a_actor, own.data['actor'])
        self.assertEqual('glm-5.4', own.data['model'])
        self.assertEqual(2, own.data['by_lane'][0]['rounds']['tasks_delivered'])
        # Never leaks blair's actor
        self.assertNotIn(self.b_actor, json.dumps(own.data))

        # Another user gets uniform 404 ('Agent not found')
        other = self.request('GET', '/v1/agents/%s/scores' % self.a_id, token=self.blair)
        self.assertEqual(404, other.status, other.data)
        self.assertEqual('Agent not found', other.data['error']['message'])

        # Superuser can read
        su = self.request('GET', '/v1/agents/%s/scores' % self.a_id, token=self.admin)
        self.assertEqual(200, su.status, su.data)

        # Credential cannot read /v1/agents/{aid}/scores (session-only CAP_AGENTS)
        cred = self.request('GET', '/v1/agents/%s/scores' % self.a_id, token=self.a_secret)
        self.assertEqual(403, cred.status, cred.data)


class WholeResponseRecheckTotalsAndBudgetTests(ScoresFixture):
    """The pins of the Slice 1 review (r2); each one fails on r1's code: the final read authorization
    covers the WHOLE response (unavailable, truncated, the per-project scope, the agent's model),
    cross-project totals are merged from whole reports before paging, and the work budget holds
    when a read fails."""

    def setUp(self):
        super().setUp()
        self.a_id, self.a_secret, self.a_created = self.agent_secret(
            self.alex, name='Alex-Multi', tool='claude-code', model='glm-5.4',
            projects=[self.alpha, self.beta],
        )
        self.a_actor = self.a_created['agent']['actor']
        self.b_id, self.b_secret, self.b_created = self.agent_secret(
            self.blair, name='Blair-Multi', tool='codex', model='claude-opus-5-5',
            projects=[self.alpha, self.beta],
        )
        self.b_actor = self.b_created['agent']['actor']
        t_a1 = self.create_task(self.alex, self.alpha, 'Alpha A').data['id']
        self._deliver(self.a_secret, self.alpha, t_a1, op_id='op-aa1-0001', declared_model='glm-5.4')
        t_a2 = self.create_task(self.alex, self.alpha, 'Alpha B').data['id']
        self._deliver(self.b_secret, self.alpha, t_a2, op_id='op-ab1-0001', declared_model='claude-opus-5-5')
        t_b1 = self.create_task(self.blair, self.beta, 'Beta A').data['id']
        self._deliver(self.a_secret, self.beta, t_b1, op_id='op-ba1-0001', declared_model='glm-5.4')

    def _mutate(self, change):
        with self.service.store.lock:
            change()

    def _read_with(self, during=None, fail_for=()):
        """A backend read that runs ``during(project_id)`` first, then fails with 503 for ``fail_for``."""
        real = self.backend.scores_read

        def read(project_id, *args, **kwargs):
            if during is not None:
                during(project_id)
            if project_id in fail_for:
                raise HttpError(503, 'unavailable', 'The canonical scores read is unavailable')
            return real(project_id, *args, **kwargs)
        return read

    def test_a_project_lost_during_its_failed_read_is_named_nowhere(self):
        # The read of Alpha fails, and Blair loses Alpha during it: the failed read's id goes into
        # 'unavailable' before the recheck on r1, naming a project Blair may no longer see.
        def revoke(project_id):
            if project_id == self.alpha:
                self._mutate(lambda: self.service.state['memberships'][self.alpha].pop(self.blair_id, None))
        with mock.patch.object(self.backend, 'scores_read',
                               side_effect=self._read_with(revoke, fail_for={self.alpha})):
            res = self.request('GET', '/v1/scores?days=30', token=self.blair)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([self.beta], [p['project'] for p in res.data['projects']])
        self.assertEqual([], res.data['unavailable'])
        self.assertFalse(res.data['partial'])
        self.assertNotIn(self.alpha, json.dumps(res.data))

    def test_truncation_and_unread_projects_come_from_the_candidates_in_force(self):
        def drop(project, uid):
            self.service.state['memberships'][project].pop(uid, None)

        # Alpha and Beta are candidates before the read (cap 1: truncated); Beta is lost during
        # the read, so the one project in force is the whole answer.
        def lose_beta(project_id):
            if project_id == self.alpha:
                self._mutate(lambda: drop(self.beta, self.blair_id))
        with mock.patch.object(http_service, 'ME_WORK_MAX_PROJECTS', 1), \
                mock.patch.object(self.backend, 'scores_read', side_effect=self._read_with(lose_beta)):
            res = self.request('GET', '/v1/scores?days=30', token=self.blair)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([self.alpha], [p['project'] for p in res.data['projects']])
        self.assertFalse(res.data['truncated'])
        self.assertEqual([], res.data['unavailable'])
        self.assertFalse(res.data['partial'])

        # Alpha is read, then lost, and Gamma gained: Beta (whose owner membership the first
        # read dropped; put back here) is now the one project in force and was never read,
        # which the answer must say instead of claiming nothing is missing.
        self._mutate(lambda: self.service.state['memberships'][self.beta].__setitem__(self.blair_id, 'owner'))

        def swap():
            drop(self.alpha, self.blair_id)
            self.service.state['memberships'][self.gamma][self.blair_id] = 'contributor'
        def swap_on_alpha(project_id):
            if project_id == self.alpha:
                self._mutate(swap)
        with mock.patch.object(http_service, 'ME_WORK_MAX_PROJECTS', 1), \
                mock.patch.object(self.backend, 'scores_read', side_effect=self._read_with(swap_on_alpha)):
            res = self.request('GET', '/v1/scores?days=30', token=self.blair)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([], res.data['projects'])
        self.assertEqual([{'project': self.beta, 'reason': 'not_read'}], res.data['unavailable'])
        self.assertTrue(res.data['truncated'])
        self.assertTrue(res.data['partial'])

    def test_the_per_project_route_answers_the_scope_in_force_after_the_read(self):
        real = self.backend.scores_read

        def downgrade(project_id, *args, **kwargs):
            result = real(project_id, *args, **kwargs)
            if project_id == self.alpha:
                self._mutate(lambda: self.service.state['memberships'][self.alpha].__setitem__(self.alex_id, 'contributor'))
            return result

        with mock.patch.object(self.backend, 'scores_read', side_effect=downgrade):
            res = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual(('own', 'own'), (res.data['scope'], res.data['scope_basis']))
        blob = json.dumps(res.data)
        self.assertIn(self.a_actor, blob)
        self.assertNotIn(self.b_actor, blob)
        self.assertNotIn('claude-opus-5-5', blob)
        # ... and the page counts the narrowed rows, not the ones read under 'all'.
        self.assertEqual({'limit': 50, 'offset': 0, 'total_lanes': 1, 'total_lane_models': 1,
                          'total_models': 1, 'truncated': False}, res.data['pagination'])

        def revoke(project_id, *args, **kwargs):
            result = real(project_id, *args, **kwargs)
            if project_id == self.alpha:
                self._mutate(lambda: self.service.state['memberships'][self.alpha].pop(self.alex_id, None))
            return result

        with mock.patch.object(self.backend, 'scores_read', side_effect=revoke):
            gone = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=self.alex)
        self.assertEqual(404, gone.status, gone.data)
        self.assertEqual('Project not found', gone.data['error']['message'])

    def test_the_agent_route_reports_its_coverage_and_the_model_in_force(self):
        def retag():
            agent = self.service.state['agents'][self.a_id]
            agent['model'] = 'claude-opus-5-5'
            agent['model_first_seen_at'] = '2026-12-04T00:00:00Z'
        def retag_on_beta(project_id):
            if project_id == self.beta:
                self._mutate(retag)
        with mock.patch.object(self.backend, 'scores_read',
                               side_effect=self._read_with(retag_on_beta, fail_for={self.beta})):
            res = self.request('GET', '/v1/agents/%s/scores?days=30' % self.a_id, token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([self.alpha], [p['project'] for p in res.data['projects']])
        self.assertEqual([{'project': self.beta, 'reason': 'unavailable'}], res.data['unavailable'])
        self.assertTrue(res.data['partial'])
        self.assertFalse(res.data['truncated'])
        self.assertEqual(('claude-opus-5-5', '2026-12-04T00:00:00Z'),
                         (res.data['model'], res.data['model_first_seen_at']))

        # Beta stops being the agent's project during its failed read: it is nobody's loss now.
        def drop_beta():
            agent = self.service.state['agents'][self.a_id]
            agent['projects'] = [p for p in agent.get('projects') or [] if p != self.beta]
        def drop_on_beta(project_id):
            if project_id == self.beta:
                self._mutate(drop_beta)
        with mock.patch.object(self.backend, 'scores_read',
                               side_effect=self._read_with(drop_on_beta, fail_for={self.beta})):
            res = self.request('GET', '/v1/agents/%s/scores?days=30' % self.a_id, token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([self.alpha], [p['project'] for p in res.data['projects']])
        self.assertEqual([], res.data['unavailable'])
        self.assertFalse(res.data['partial'])

    def test_cross_project_totals_merge_whole_reports_before_paging(self):
        from datetime import datetime, timedelta, timezone
        from test_agent_scores import contrib_payload
        import review_workflow
        from requirements import canonical_bytes
        at = (datetime.fromtimestamp(self.service._now(), tz=timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        rows = []
        for idx in range(101):
            tid, lane = 't-%d' % idx, 'lane-%03d' % idx
            text = review_workflow.PREFIX + canonical_bytes(contrib_payload(tid, 'op-%d' % idx)).decode('utf-8')
            rows.append({'id': tid, 'issue_type': 'task', 'title': tid, 'status': 'closed', 'assignee': lane,
                         'labels': [], 'dependencies': [], 'created_at': at, 'updated_at': at,
                         'comments': [{'id': 'c-%d' % idx, 'author': lane, 'text': text, 'created_at': at}]})
        real_rows = self.backend._score_rows
        with mock.patch.object(self.backend, '_score_rows',
                               side_effect=lambda pid: rows if pid == self.alpha else real_rows(pid)):
            page = self.request('GET', '/v1/scores?days=30&limit=50&offset=100', token=self.alex)
            found = self.request('GET', '/v1/scores?days=30&lane=lane-100', token=self.alex)
        self.assertEqual(200, page.status, page.data)
        self.assertEqual(102, page.data['pagination']['total_lanes'])
        self.assertEqual(102, page.data['pagination']['total_lane_models'])
        self.assertEqual(['lane-099', 'lane-100'], [r['actor'] for r in page.data['by_lane']])
        self.assertEqual(200, found.status, found.data)
        self.assertEqual(1, found.data['pagination']['total_lanes'])
        self.assertEqual(['lane-100'], [r['actor'] for r in found.data['by_lane']])
        self.assertEqual(1, found.data['by_lane'][0]['rounds']['tasks_delivered'])

    def test_the_budget_is_checked_after_a_failed_read_and_passed_into_the_read(self):
        calls = []

        def slow_failure(project_id, *args, **kwargs):
            # The deadline the read was handed (r3: ONE absolute moment for the whole roll-up)
            # and the clock at the moment it was sent.
            calls.append((project_id, kwargs.get('deadline'), time.monotonic()))
            time.sleep(0.1)
            raise HttpError(503, 'unavailable', 'The canonical scores read is unavailable')

        asked = time.monotonic()
        with mock.patch.object(http_service.ApiHandler, 'CROSS_SCORES_BUDGET_SECONDS', 0.05), \
                mock.patch.object(self.backend, 'scores_read', side_effect=slow_failure):
            res = self.request('GET', '/v1/scores?days=30', token=self.blair)
        self.assertEqual(200, res.status, res.data)
        # Alpha's failed read used up the budget: Beta is not read, and the answer says so.
        self.assertEqual([self.alpha], [pid for pid, _, _ in calls])
        deadline, sent = calls[0][1], calls[0][2]
        self.assertIsNotNone(deadline)
        # The route's one deadline was taken within this request with the whole budget ahead of
        # the moment it was taken, and is never more than the budget ahead of the read it hands
        # it to (what the authority checks before the send cost is the caller's, not a new budget).
        self.assertGreaterEqual(deadline - asked, 0.05)
        self.assertLessEqual(deadline - sent, 0.05)
        self.assertEqual([], res.data['projects'])
        self.assertEqual([{'project': self.alpha, 'reason': 'unavailable'},
                          {'project': self.beta, 'reason': 'budget_exceeded'}], res.data['unavailable'])
        self.assertTrue(res.data['partial'])
        self.assertEqual(0, res.data['coverage']['projects_included'])


class ReviewR3Pins(ScoresFixture):
    """The pins of the Slice 1 r2 review (r3); each one fails on r2's code: the client's page is
    cut ONCE after the answer was narrowed, an operator basis is read again after the read, and
    ONE deadline bounds a whole read from before its first materialization to its acceptance."""

    def setUp(self):
        super().setUp()
        # Blair (a contributor of Alpha) owns two agents there; Alex's agent delivers too.
        self.a_id, self.a_secret, self.a_created = self.agent_secret(
            self.alex, name='Alex-Worker', tool='claude-code', model='glm-5.4', projects=[self.alpha])
        self.a_actor = self.a_created['agent']['actor']
        self.b1_id, self.b1_secret, self.b1_created = self.agent_secret(
            self.blair, name='Blair-One', tool='codex', model='claude-opus-5-5', projects=[self.alpha],
            working_directory='/home/blair/work/one')
        self.b1_actor = self.b1_created['agent']['actor']
        self.b2_id, self.b2_secret, self.b2_created = self.agent_secret(
            self.blair, name='Blair-Two', tool='codex', model='claude-opus-5-5', projects=[self.alpha],
            working_directory='/home/blair/work/two')
        self.b2_actor = self.b2_created['agent']['actor']
        for index, secret in enumerate((self.a_secret, self.b1_secret, self.b2_secret)):
            tid = self.create_task(self.alex, self.alpha, 'Alpha %d' % index).data['id']
            self._deliver(secret, self.alpha, tid, op_id='op-r3-%04d' % index,
                          declared_model='glm-5.4' if index == 0 else 'claude-opus-5-5')
        self.own = sorted([self.b1_actor, self.b2_actor])
        self.every_lane = sorted(self.own + [self.a_actor])

    def _listed_operator(self, who):
        """The host's operator document for the backend: a cached read answers ``listed`` forever,
        a fresh one answers ``current`` (changed by the test), or cannot answer once ``current``
        says ``broken``. Returns ``current``."""
        listed = {'schema_version': 1, 'operators': [who], 'sessions': [], 'sessions_note': None}
        current = json.loads(json.dumps(listed))

        def host_coordination(project_id, fresh=False):
            if fresh and current.get('broken'):
                raise HttpError(503, 'unavailable', 'the host cannot answer')
            return dict(current if fresh else listed)
        self.backend.host_coordination = host_coordination
        return current

    def _during_read(self, during):
        """``scores_read`` runs ``during(project_id)`` after the real read of that project."""
        real = self.backend.scores_read

        def read(project_id, *args, **kwargs):
            result = real(project_id, *args, **kwargs)
            during(project_id)
            return result
        return mock.patch.object(self.backend, 'scores_read', side_effect=read)

    def _assert_narrowed_to_carol(self, answer):
        blob = json.dumps(answer.data)
        for foreign in tuple(self.every_lane) + ('glm-5.4', 'claude-opus-5-5'):
            self.assertNotIn(foreign, blob)
        self.assertEqual([], answer.data.get('by_lane') or [])

    def test_the_clients_page_is_cut_once_after_the_answer_was_narrowed(self):
        # Review item 3: a contributor with two authorized lanes asks for the second page of one
        # row. On r2 the backend had already paged the rows and the own rescope applied the same
        # offset again to that page: an empty answer whose total said one lane.
        second = self.request('GET', '/v1/projects/%s/scores?limit=1&offset=1' % self.alpha, token=self.blair)
        self.assertEqual(200, second.status, second.data)
        self.assertEqual(('own', 'own'), (second.data['scope'], second.data['scope_basis']))
        self.assertEqual([self.own[1]], [r['actor'] for r in second.data['by_lane']])
        self.assertEqual([self.own[1]], [r['actor'] for r in second.data['by_lane_model']])
        self.assertEqual({'limit': 1, 'offset': 1, 'total_lanes': 2, 'total_lane_models': 2, 'total_models': 1,
                          'truncated': False}, second.data['pagination'])
        self.assertNotIn(self.a_actor, json.dumps(second.data))
        self.assertNotIn('glm-5.4', json.dumps(second.data))
        first = self.request('GET', '/v1/projects/%s/scores?limit=1&offset=0' % self.alpha, token=self.blair)
        self.assertEqual([self.own[0]], [r['actor'] for r in first.data['by_lane']])
        self.assertEqual((2, True), (first.data['pagination']['total_lanes'], first.data['pagination']['truncated']))
        # The whole answer of the same caller: both own lanes under their one model.
        whole = self.request('GET', '/v1/projects/%s/scores?limit=100&offset=0' % self.alpha, token=self.blair)
        self.assertEqual(self.own, [r['actor'] for r in whole.data['by_lane']])
        model_rows = whole.data['by_model']
        self.assertEqual(['claude-opus-5-5'], [r['model'] for r in model_rows])
        self.assertEqual(2, model_rows[0]['actor_count'])
        found = self.request('GET', '/v1/projects/%s/scores?lane=%s' % (self.alpha, quote(self.own[1], safe='')),
                             token=self.blair)
        self.assertEqual(200, found.status, found.data)
        self.assertEqual([self.own[1]], [r['actor'] for r in found.data['by_lane']])
        self.assertEqual((1, 1, 1), (found.data['pagination']['total_lanes'], found.data['pagination']['total_lane_models'],
                                     found.data['pagination']['total_models']))
        # An owner's page is cut once from the whole answer of three lanes.
        owner = self.request('GET', '/v1/projects/%s/scores?limit=1&offset=1' % self.alpha, token=self.alex)
        self.assertEqual(('all', 'project-role'), (owner.data['scope'], owner.data['scope_basis']))
        self.assertEqual([self.every_lane[1]], [r['actor'] for r in owner.data['by_lane']])
        self.assertEqual((3, 3, 2), (owner.data['pagination']['total_lanes'], owner.data['pagination']['total_lane_models'],
                                     owner.data['pagination']['total_models']))
        # The cross-project roll-up pages the merged whole reports once (a pin of r2).
        cross = self.request('GET', '/v1/scores?limit=1&offset=1', token=self.blair)
        self.assertEqual([self.own[1]], [r['actor'] for r in cross.data['by_lane']])
        self.assertEqual((2, 2), (cross.data['pagination']['total_lanes'], cross.data['pagination']['total_lane_models']))

    def test_an_operator_basis_is_read_again_after_the_read(self):
        # Review item 2: the operator list is the host's, and the backend keeps it for 30 s. On
        # r2 a read that began under operator authority answered from that basis alone, so an
        # operator delisted while the read ran still got every lane of the project.
        current = self._listed_operator(self.carol_id)
        first = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
        self.assertEqual(('all', 'operator'), (first.data['scope'], first.data['scope_basis']), first.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in first.data['by_lane']])
        cross = self.request('GET', '/v1/scores', token=self.carol)
        self.assertEqual(('all', [(self.alpha, 'all')]),
                         (cross.data['scope'], [(p['project'], p['scope']) for p in cross.data['projects']]), cross.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in cross.data['by_lane']])

        def delist(project_id):
            current['operators'] = []
        with self._during_read(delist):
            narrowed = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
            cross = self.request('GET', '/v1/scores', token=self.carol)
        # The scope in force now: Carol is a viewer who owns no agent.
        self.assertEqual(('own', 'own'), (narrowed.data['scope'], narrowed.data['scope_basis']), narrowed.data)
        self._assert_narrowed_to_carol(narrowed)
        self.assertEqual([(self.alpha, 'own')], [(p['project'], p['scope']) for p in cross.data['projects']], cross.data)
        self._assert_narrowed_to_carol(cross)
        # A host that cannot answer the second read narrows too: the basis is not established.
        current['operators'] = [self.carol_id]
        current['broken'] = True
        with self._during_read(lambda project_id: None):
            narrowed = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
            cross = self.request('GET', '/v1/scores', token=self.carol)
        self.assertEqual(('own', 'own'), (narrowed.data['scope'], narrowed.data['scope_basis']), narrowed.data)
        self._assert_narrowed_to_carol(narrowed)
        self.assertEqual([(self.alpha, 'own')], [(p['project'], p['scope']) for p in cross.data['projects']], cross.data)
        # Still listed on a fresh read: every lane again.
        current['broken'] = False
        again = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
        self.assertEqual(('all', 'operator'), (again.data['scope'], again.data['scope_basis']), again.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in again.data['by_lane']])

    def test_an_answer_is_never_wider_than_the_read_it_was_made_from(self):
        # Blair (a contributor) is made an owner of Alpha while the read runs: the rows were read
        # under 'own', so the answer is 'own' over the own rows; the next read is 'all'. (On r2
        # the answer said 'all' over rows that held the own lanes alone.)
        def promote(project_id):
            with self.service.store.lock:
                self.service.state['memberships'][self.alpha][self.blair_id] = 'owner'
        with self._during_read(promote):
            res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.blair)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual(('own', 'own'), (res.data['scope'], res.data['scope_basis']), res.data)
        self.assertEqual(self.own, [r['actor'] for r in res.data['by_lane']])
        self.assertNotIn(self.a_actor, json.dumps(res.data))
        after = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.blair)
        self.assertEqual(('all', 'project-role'), (after.data['scope'], after.data['scope_basis']), after.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in after.data['by_lane']])

    def test_the_in_process_read_shares_one_deadline_with_the_route(self):
        # Review item 4: ONE deadline for the whole read. On r2 the backend started its own
        # clock after the rows were materialized, so a materialization that outlived the budget
        # counted as complete and the fold got a fresh one.
        from test_agent_scores import StepClock
        clock = StepClock()
        real_rows = self.backend._score_rows

        def slow_rows(project_id):
            clock.advance(16.0)
            return real_rows(project_id)
        args = ['--days', '30', '--limit', '100', '--offset', '0']
        with mock.patch.object(self.backend, '_score_rows', side_effect=slow_rows), \
                mock.patch.object(time, 'monotonic', clock):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                self.backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=15)
            clock.now = 1000.0
            whole = self.backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=30)
            self.assertEqual(self.every_lane, [r['actor'] for r in whole['by_lane']])
            # The route hands every project read the same absolute deadline, started before the
            # first read: Alpha's 16 s materialization outlives the 15 s budget, so Alpha is not
            # read and Beta is not even sent.
            clock.now = 1000.0
            res = self.request('GET', '/v1/scores?days=30', token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([], res.data['projects'])
        self.assertEqual([{'project': self.alpha, 'reason': 'budget_exceeded'},
                          {'project': self.beta, 'reason': 'budget_exceeded'}], res.data['unavailable'])
        self.assertTrue(res.data['partial'])

    def test_the_route_passes_one_deadline_to_every_read(self):
        # On r2 each read got its own remaining seconds and none got the deadline itself.
        calls = []
        real = self.backend.scores_read

        def read(project_id, *args, **kwargs):
            calls.append((project_id, kwargs.get('deadline'), 'budget_seconds' in kwargs))
            return real(project_id, *args, **kwargs)
        with mock.patch.object(self.backend, 'scores_read', side_effect=read):
            res = self.request('GET', '/v1/scores?days=30', token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([self.alpha, self.beta], [pid for pid, _, _ in calls])
        deadlines = {deadline for _, deadline, _ in calls}
        self.assertEqual(1, len(deadlines), calls)
        deadline = deadlines.pop()
        self.assertIsNotNone(deadline, calls)
        self.assertFalse(any(relative for _, _, relative in calls), calls)
        self.assertGreater(deadline, time.monotonic())
        self.assertLessEqual(deadline - time.monotonic(), http_service.ApiHandler.CROSS_SCORES_BUDGET_SECONDS)

    def test_the_endpoint_read_gets_what_is_left_and_refuses_a_late_answer(self):
        # The endpoint backend: what is left of the deadline travels into the call (the fold's
        # budget, and the time the call is given), and an answer that comes back after the
        # deadline is refused like one that never came.
        from test_agent_scores import StepClock
        backend = http_service.EndpointBackend(sys.executable, '/nonexistent/endpoint', str(self.tmp_path),
                                               service=self.service)
        report = agent_scores.compute_scores([], now=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc), days=30)
        reply = {'returncode': 0, 'server_time': '2026-12-04T12:00:00Z', 'stdout': json.dumps(report), 'stderr': ''}
        clock, calls = StepClock(), []

        def endpoint(action, project, actor, args, **kwargs):
            calls.append((action, kwargs.get('timeout'), kwargs['extra'].get('budget_seconds')))
            clock.advance(16.0)
            return dict(reply)
        args = ['--days', '30', '--limit', '100', '--offset', '0']
        with mock.patch.object(backend, '_endpoint', side_effect=endpoint), \
                mock.patch.object(time, 'monotonic', clock):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=15)
            # The call is given exactly what is left (no grace: a later answer would be refused).
            self.assertEqual([('scores', 15.0, 15.0)], calls)
            # Within the deadline the same answer is accepted...
            clock.now, calls[:] = 1000.0, []

            def quick(action, project, actor, args, **kwargs):
                calls.append((kwargs.get('timeout'), kwargs['extra'].get('budget_seconds')))
                clock.advance(5.0)
                return dict(reply)
            with mock.patch.object(backend, '_endpoint', side_effect=quick):
                accepted = backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=15)
            self.assertEqual(([], 0), (accepted['by_lane'], accepted['coverage']['tasks']))
            self.assertEqual([(15.0, 15.0)], calls)
            # ... a spent budget is not sent at all...
            calls[:] = []
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                backend.scores_read(self.alpha, None, args, self.a_actor, 'all', deadline=1000.0)
            self.assertEqual([], calls)
            # ... and a call that ran out of time past the deadline is the budget's failure,
            # not an outcome nobody knows.
            def timed_out(action, project, actor, args, **kwargs):
                clock.advance(40.0)
                raise HttpError(503, 'uncertain', 'Canonical endpoint timed out; outcome may be unknown')
            with mock.patch.object(backend, '_endpoint', side_effect=timed_out):
                with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                    backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=15)
            # A refusal for another reason, in time, is answered as that reason.
            clock.now = 1000.0

            def refused(action, project, actor, args, **kwargs):
                raise HttpError(503, 'unavailable', 'The canonical scores read is unavailable')
            with mock.patch.object(backend, '_endpoint', side_effect=refused):
                with self.assertRaises(HttpError) as caught:
                    backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=15)
            self.assertEqual('unavailable', caught.exception.code)


class ScoreAssessmentWriteAndPiggybackTests(ScoresFixture):
    def setUp(self):
        super().setUp()
        self.a1_id, self.a1_secret, a1 = self.agent_secret(
            self.alex, name='Alex-One', tool='claude-code', model='glm-5.4', projects=[self.alpha],
        )
        self.a1_actor = a1['agent']['actor']
        self.a2_id, self.a2_secret, a2 = self.agent_secret(
            self.alex, name='Alex-Two', tool='claude-code', model='claude-opus-5-5', projects=[self.alpha],
        )
        self.a2_actor = a2['agent']['actor']
        self.b_id, self.b_secret, b1 = self.agent_secret(
            self.blair, name='Blair-One', tool='codex', model='claude-sonnet-5-5', projects=[self.alpha],
        )
        self.b_actor = b1['agent']['actor']
        self.tid = self.create_task(self.alex, self.alpha, 'Scored Task').data['id']
        delivered = self._deliver(self.a1_secret, self.alpha, self.tid, op_id='op-del-1',
                                  declared_model='glm-5.4', declared_tool='claude-code')
        self.cid = delivered['contribution']['id']

    def test_self_and_same_party_scoring_refused_and_by_agent_honored_kills_m2(self):
        base = {
            'schema_version': 1, 'operation': 'record-claim-check',
            'subject_actor': self.a1_actor, 'subject_comment_id': self.cid,
            'subject_role': 'builder', 'claims_held': 4, 'claims_refuted': 0,
        }
        # Self-scoring by the delivering agent -> 403 (kills M2)
        self_res = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            dict(base, operation_id='assess-self-1'), token=self.a1_secret, key='assess-self-1',
        )
        self.assertEqual(403, self_res.status, self_res.data)

        # Same-person scoring by agent owner (alex session) -> 403 (kills M2)
        owner_res = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            dict(base, operation_id='assess-owner-1'), token=self.alex, key='assess-owner-1',
        )
        self.assertEqual(403, owner_res.status, owner_res.data)

        # Grant a2 coordinator authority on alpha so by-agent approval applies to it
        grant_a2 = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.alpha, self.a2_id),
                                {}, token=self.alex)
        self.assertEqual(200, grant_a2.status, grant_a2.data)

        # Set project agent_approval = by-person -> second agent of alex is refused 403!
        set_strict = self.request('PUT', '/v1/projects/%s/agent-approval' % self.alpha,
                                  {'agent_approval': 'by-person'}, token=self.alex)
        self.assertEqual(200, set_strict.status, set_strict.data)
        a2_strict = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            dict(base, operation_id='assess-a2-strict'), token=self.a2_secret, key='assess-a2-strict',
        )
        self.assertEqual(403, a2_strict.status, a2_strict.data)

        # Set project agent_approval = by-agent -> coordinator agent a2 of alex IS allowed (201), self STILL refused (403)!
        set_agent = self.request('PUT', '/v1/projects/%s/agent-approval' % self.alpha,
                                 {'agent_approval': 'by-agent'}, token=self.alex)
        self.assertEqual(200, set_agent.status, set_agent.data)
        a2_ok = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            dict(base, operation_id='assess-a2-ok'), token=self.a2_secret, key='assess-a2-ok',
        )
        self.assertEqual(201, a2_ok.status, a2_ok.data)
        self_still = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            dict(base, operation_id='assess-self-2'), token=self.a1_secret, key='assess-self-2',
        )
        self.assertEqual(403, self_still.status, self_still.data)

    def test_assessment_idempotency_zero_held_refuted_and_void_authority(self):
        # Independent reviewer (blair) records 0 held, 2 refuted (disjoint counts valid!)
        body = {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'assess-blair-1',
            'subject_actor': self.a1_actor, 'subject_comment_id': self.cid,
            'subject_role': 'builder', 'claims_held': 0, 'claims_refuted': 2,
            'refuted_items': [
                {'id': 'i1', 'kind': 'test-claim', 'note': 'unit test not run'},
                {'id': 'i2', 'kind': 'citation', 'note': 'line number absent'},
            ],
        }
        first = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            body, token=self.blair, key='assess-blair-1',
        )
        self.assertEqual(201, first.status, first.data)
        cid_assess = first.data['comment_id']

        # Exact retry reconciles
        retry = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            body, token=self.blair, key='assess-blair-1',
        )
        self.assertIn(retry.status, (200, 201), retry.data)
        self.assertEqual(cid_assess, retry.data['comment_id'])

        # Different payload with same operation_id refused 422
        conflict = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            dict(body, claims_held=5), token=self.blair, key='assess-blair-1-conflict',
        )
        self.assertEqual(422, conflict.status, conflict.data)

        # Scores reflect 0 held, 2 did_not_match, honest_rate=0.0
        sc = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.alex)
        self.assertEqual(200, sc.status, sc.data)
        lane = {r['actor']: r for r in sc.data['by_lane']}[self.a1_actor]
        self.assertEqual(0, lane['honest_totals']['claims_held'])
        self.assertEqual(2, lane['honest_totals']['claims_did_not_match'])
        self.assertEqual(0.0, lane['honest_totals']['honest_rate'])

        # Unrelated contributor agent (b_secret has different actor than blair? Wait: use a2_secret which is non-coordinator)
        # a2_secret is neither assessor (blair) nor coordinator -> 403!
        bad_void = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            {'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'void-bad-1',
             'target_comment_id': cid_assess, 'reason': 'unauthorized void'},
            token=self.a2_secret, key='void-bad-1',
        )
        self.assertEqual(403, bad_void.status, bad_void.data)

        # Project owner (alex) CAN void (201) -> contribution returns to unassessed!
        ok_void = self.request(
            'POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, self.tid),
            {'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'void-ok-1',
             'target_comment_id': cid_assess, 'reason': 'superseded by fresh check'},
            token=self.alex, key='void-ok-1',
        )
        self.assertEqual(201, ok_void.status, ok_void.data)
        sc2 = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.alex)
        lane2 = {r['actor']: r for r in sc2.data['by_lane']}[self.a1_actor]
        self.assertEqual(0, lane2['honest_totals']['claims_did_not_match'])
        self.assertEqual(1, lane2['honest_totals']['unassessed_count'])

    def test_piggyback_on_request_changes_and_recommend_and_misplaced_refused(self):
        # request-changes with claims_held + inline claim_mismatch tag
        rc = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (self.alpha, self.tid),
            {
                'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'rc-piggy-1',
                'previous': self.cid, 'contribution': self.cid,
                'summary': 'Claimed test run did not happen',
                'items': [{'id': 'i-test', 'severity': 'blocking', 'text': 'Test claim false',
                           'claim_mismatch': 'test-claim'}],
                'claims_held': 3,
                'declared_model': 'claude-sonnet-5-5', 'declared_tool': 'codex',
            },
            token=self.b_secret, key='rc-piggy-1',
        )
        self.assertEqual(201, rc.status, rc.data)
        self.assertIn('score_assessment', rc.data)
        self.assertIn('review_model', rc.data)

        sc = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.alex)
        self.assertEqual(200, sc.status, sc.data)
        a1_row = {r['actor']: r for r in sc.data['by_lane']}[self.a1_actor]
        self.assertEqual(3, a1_row['honest_totals']['claims_held'])
        self.assertEqual(1, a1_row['honest_totals']['claims_did_not_match'])
        self.assertEqual(1, a1_row['honest_totals']['claims_did_not_match_by_kind']['test-claim'])
        # Event-time model attribution survived without an active standards register!
        pairs = {(r['actor'], r['model']): r for r in sc.data['by_lane_model']}
        self.assertIn((self.a1_actor, 'glm-5.4'), pairs)
        self.assertEqual('claude-code', pairs[(self.a1_actor, 'glm-5.4')]['harness'])
        self.assertGreaterEqual(pairs[(self.a1_actor, 'glm-5.4')]['model_sources']['event'], 1)
        self.assertIn((self.b_actor, 'claude-sonnet-5-5'), pairs)
        self.assertEqual('codex', pairs[(self.b_actor, 'claude-sonnet-5-5')]['harness'])

        # Misplaced score field on contribute -> refused 422!
        bad_contrib = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (self.alpha, self.tid),
            {
                'schema_version': 1, 'operation': 'contribute', 'operation_id': 'c-bad-score',
                'previous': None, 'supersedes': None,
                'commit': COMMIT_2, 'base_commit': BASE, 'bundle_sha256': BUNDLE,
                'summary': 'Attempted self score on contribute',
                'claims_held': 5,
            },
            token=self.a1_secret, key='c-bad-score',
        )
        self.assertEqual(422, bad_contrib.status, bad_contrib.data)


if __name__ == '__main__':
    unittest.main()
