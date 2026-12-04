"""HTTP and authorization contract tests for agent scores (kittrial-5bb.650.4 Slice 1).

Covers:
- agent.model, model_first_seen_at, model_history on POST/PATCH /v1/agents, PATCH /v1/agents/me,
  GET /v1/projects/{pid}/agents, and backwards-compatible legacy agents (None);
- per-project GET /v1/projects/{pid}/scores scope='all' vs scope='own' across roles + uniform 404 (kills M1);
- cross-project GET /v1/scores mixed roles, mid-read revocation/downgrade re-check (kills M4),
  ME_WORK_MAX_PROJECTS cap, and GET /v1/agents/{aid}/scores owner-only 404;
- POST /v1/projects/{pid}/tasks/{tid}/score-assessments party independence, by-agent vs by-person
  (kills M2), idempotency, void authority, and review piggyback (claims_held / claim_mismatch /
  standards-independent review-model-v1).
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_scores
import http_service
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

        # Clearing model via PATCH /v1/agents/{aid} sets model=None while preserving model_history
        cleared = self.request('PATCH', '/v1/agents/%s' % aid, {'model': None}, token=self.alex)
        self.assertEqual(200, cleared.status, cleared.data)
        self.assertIsNone(cleared.data['model'])
        self.assertIsNone(cleared.data['model_first_seen_at'])
        self.assertEqual(2, len(self.service.state['agents'][aid]['model_history']))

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
