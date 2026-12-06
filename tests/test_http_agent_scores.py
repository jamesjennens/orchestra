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
- Slice 1 r3 review pins (r4, ReviewR4Pins): the host's operator decision is carried into the
  route's final lock and any service-based scope is decided there; nothing is accepted once the
  deadline has passed, however it was spent, and the host's question is bounded; the endpoint
  call gets what is left of the deadline after the save before it.
- Slice 1 r4 review pins (r5, ReviewR5Pins): a void written by an agent holding a coordinator
  grant is honoured by every scores read, the grant being judged live at the write and at each
  read; the capability the route asks the endpoint for, for a score write, is one the endpoint's
  web authority table accepts; the per-agent route accepts nothing past its deadline.
- Opus's r5 review pins (r7, ReviewR7Pins): a coordinator grant lives with the project, so an
  agent granted in another project alone has no standing to void in this one, by the write and
  in the fold.
"""
import json
import subprocess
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

try:
    import endpoint
except ImportError:                                   # fcntl: the endpoint is POSIX only
    endpoint = None

# The pins that run the real endpoint in place of the service's process (the r6 pins of the
# endpoint backend) skip off POSIX, as tests/test_endpoint_authority_block.py does.
POSIX = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')

COMMIT_2 = 'd' * 40
#: The compact score summary the roster and the brief attach (plan section 3.3), by its exact keys.
SUMMARY_KEYS = {'model', 'rounds_avg', 'tasks_approved', 'honest_claims', 'blocking_per_round',
                'median_reply_s', 'recent_stalls'}


def microseconds(seconds):
    """A duration in whole microseconds: a budget compared against the real clock is compared to
    the microsecond, so the rounding of a float sum (some 1e-12) decides nothing (r4)."""
    return int(round(seconds * 1e6))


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
        from test_agent_scores import StepClock
        # 2^-4 s: exactly representable, so ``moment + budget - moment`` IS the budget on every
        # platform. 0.05 is not: the sum rounds, and a clock that answers one moment twice
        # (Windows ticks every ~15 ms) shows the rounding (CI run 47474149812, r4). The clock is
        # StepClock, moved by hand: no wall clock and no rounding decide anything here.
        budget, calls, clock = 0.0625, [], StepClock()

        def slow_failure(project_id, *args, **kwargs):
            # The deadline the read was handed (r3: ONE absolute moment for the whole roll-up)
            # and the clock at the moment it was sent.
            calls.append((project_id, kwargs.get('deadline'), clock()))
            clock.advance(2 * budget)
            raise HttpError(503, 'unavailable', 'The canonical scores read is unavailable')

        asked = clock()
        with mock.patch.object(http_service.ApiHandler, 'CROSS_SCORES_BUDGET_SECONDS', budget), \
                mock.patch.object(time, 'monotonic', clock), \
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
        self.assertEqual(budget, deadline - asked)
        self.assertEqual(budget, deadline - sent)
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

        def host_coordination(project_id, fresh=False, timeout=None):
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
        budget = http_service.ApiHandler.CROSS_SCORES_BUDGET_SECONDS
        self.assertGreater(deadline, time.monotonic())
        # To the microsecond: the route's look and this one may fall on the same coarse tick, and
        # the float sum ``moment + budget`` rounds by ~1e-12 (r4, the CI float of run 47474149812).
        self.assertLessEqual(microseconds(deadline - time.monotonic()), microseconds(budget))

    def test_the_endpoint_read_gets_what_is_left_and_refuses_a_late_answer(self):
        # The endpoint backend: the deadline itself travels into the call (what is left of it
        # is the fold's budget and the time the call is given, decided at the send by ``_ask``
        # and not before the save: r4, the Slice 1 r3 review), and an answer that comes back
        # after the deadline is refused like one that never came.
        from test_agent_scores import StepClock
        backend = http_service.EndpointBackend(sys.executable, '/nonexistent/endpoint', str(self.tmp_path),
                                               service=self.service)
        report = agent_scores.compute_scores([], now=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc), days=30)
        reply = {'returncode': 0, 'server_time': '2026-12-04T12:00:00Z', 'stdout': json.dumps(report), 'stderr': ''}
        clock, calls = StepClock(), []

        def endpoint(action, project, actor, args, **kwargs):
            # No relative time is handed over; the absolute deadline is, and the fold's budget
            # is asked of the send.
            calls.append((action, kwargs.get('timeout'), kwargs.get('deadline') - clock(),
                          kwargs['extra'].get('budget_seconds')()))
            clock.advance(16.0)
            return dict(reply)
        args = ['--days', '30', '--limit', '100', '--offset', '0']
        with mock.patch.object(backend, '_endpoint', side_effect=endpoint), \
                mock.patch.object(time, 'monotonic', clock):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                backend.scores_read(self.alpha, None, args, self.a_actor, 'all', budget_seconds=15)
            # The call is given exactly what is left (no grace: a later answer would be refused).
            self.assertEqual([('scores', None, 15.0, 15.0)], calls)
            # Within the deadline the same answer is accepted...
            clock.now, calls[:] = 1000.0, []

            def quick(action, project, actor, args, **kwargs):
                calls.append((kwargs.get('deadline') - clock(), kwargs['extra'].get('budget_seconds')()))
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


class ReviewR4Pins(ScoresFixture):
    """The pins of the Slice 1 r3 review (r4); each one fails on r3's code: the host's operator
    decision is carried into the route's final lock and any service-based entitlement is decided
    there; nothing is accepted once the deadline has passed, however it was spent (the fold's
    final processing, the host's question, the wait for the lock), and the host's question is
    bounded; the endpoint call gets what is left of the deadline after the save before it."""

    def setUp(self):
        super().setUp()
        # Blair (a contributor of Alpha) owns two agents there; Alex's agent delivers too. Carol
        # (a viewer of Alpha) is ALSO made a coordinator of Alpha and listed by the host as an
        # operator: the host's basis and a service role for one caller.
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
            self._deliver(secret, self.alpha, tid, op_id='op-r4-%04d' % index,
                          declared_model='glm-5.4' if index == 0 else 'claude-opus-5-5')
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')
        self.own = sorted([self.b1_actor, self.b2_actor])
        self.every_lane = sorted(self.own + [self.a_actor])
        self.host_asks = []

    def _host_document(self, who):
        """The host's operator document for the backend (``ReviewR3Pins._listed_operator``) that
        also notes every question and the time it was given. Returns ``current``."""
        listed = {'schema_version': 1, 'operators': [who], 'sessions': [], 'sessions_note': None}
        current = json.loads(json.dumps(listed))

        def host_coordination(project_id, fresh=False, timeout=None):
            self.host_asks.append((project_id, fresh, timeout))
            if fresh and current.get('broken'):
                raise HttpError(503, 'unavailable', 'the host cannot answer')
            return dict(current if fresh else listed)
        self.backend.host_coordination = host_coordination
        return current

    def _demote_carol_after_the_fresh_question(self):
        """A writer that makes Carol a mere viewer right after the route's fresh question of the
        host (``_lanes_scope(..., fresh=True)``) and before the route's final lock."""
        real, test = http_service.ApiHandler._lanes_scope, self

        def lanes_scope(handler, principal, project_id, *args, **kwargs):
            answer = real(handler, principal, project_id, *args, **kwargs)
            if kwargs.get('fresh'):
                with test.service.store.lock:
                    test.service.state['memberships'][test.alpha][test.carol_id] = 'viewer'
            return answer
        return mock.patch.object(http_service.ApiHandler, '_lanes_scope', lanes_scope)

    def _assert_narrowed_to_carol(self, answer):
        blob = json.dumps(answer.data)
        for foreign in tuple(self.every_lane) + ('glm-5.4', 'claude-opus-5-5'):
            self.assertNotIn(foreign, blob)
        self.assertEqual([], answer.data.get('by_lane') or [])

    def _carol_coordinates_again(self):
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')

    def test_the_project_route_decides_a_service_based_scope_under_its_final_lock(self):
        # Review item 1 (r3): after an operator read the route asks the host again, and when the
        # host delists the caller or cannot answer, r3 took the fallback project role's answer
        # BEFORE its final lock: a writer demoting the caller between that question and the lock
        # kept every lane for a mere viewer (read access continues). The host's decision alone is
        # carried into the lock; the role is decided there.
        current = self._host_document(self.carol_id)
        first = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
        self.assertEqual(('all', 'operator'), (first.data['scope'], first.data['scope_basis']), first.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in first.data['by_lane']])
        for host in ('empty', 'unavailable'):
            self._carol_coordinates_again()
            current.update(operators=[] if host == 'empty' else [self.carol_id], broken=host == 'unavailable')
            with self._demote_carol_after_the_fresh_question():
                res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
            self.assertEqual(200, res.status, res.data)
            self.assertEqual(('own', 'own'), (res.data['scope'], res.data['scope_basis']), (host, res.data))
            self._assert_narrowed_to_carol(res)
            self.assertEqual('viewer', self.service.state['memberships'][self.alpha][self.carol_id])
        # The control: delisted by the host and STILL a coordinator. The project role answers
        # 'all', decided under the lock.
        self._carol_coordinates_again()
        current.update(operators=[], broken=False)
        still = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=self.carol)
        self.assertEqual(('all', 'project-role'), (still.data['scope'], still.data['scope_basis']), still.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in still.data['by_lane']])

    def test_the_cross_project_route_decides_a_service_based_scope_under_its_final_lock(self):
        # The same for the roll-up: r3 kept only ``scope == 'all'`` of the fresh question and
        # read it as a fresh operator confirmation.
        current = self._host_document(self.carol_id)
        first = self.request('GET', '/v1/scores', token=self.carol)
        self.assertEqual(('all', [(self.alpha, 'all')]),
                         (first.data['scope'], [(p['project'], p['scope']) for p in first.data['projects']]),
                         first.data)
        for host in ('empty', 'unavailable'):
            self._carol_coordinates_again()
            current.update(operators=[] if host == 'empty' else [self.carol_id], broken=host == 'unavailable')
            with self._demote_carol_after_the_fresh_question():
                res = self.request('GET', '/v1/scores', token=self.carol)
            self.assertEqual(200, res.status, res.data)
            self.assertEqual([(self.alpha, 'own')], [(p['project'], p['scope']) for p in res.data['projects']],
                             (host, res.data))
            self._assert_narrowed_to_carol(res)
            self.assertEqual([], res.data['unavailable'])
            self.assertFalse(res.data['partial'])
        self._carol_coordinates_again()
        current.update(operators=[], broken=False)
        still = self.request('GET', '/v1/scores', token=self.carol)
        self.assertEqual([(self.alpha, 'all')], [(p['project'], p['scope']) for p in still.data['projects']],
                         still.data)
        self.assertEqual(self.every_lane, [r['actor'] for r in still.data['by_lane']])

    def test_nothing_is_accepted_once_the_deadline_has_passed_however_it_was_spent(self):
        # Review item 2 (r3): the roll-up accepted a report whose final processing ran past the
        # deadline, answered after a 16 s host question as if nothing was unavailable, and never
        # looked at the clock under its final lock (200, partial=false, nothing unavailable at
        # second 16). A project not accepted by the deadline is ``budget_exceeded``: partial stays.
        from test_agent_scores import StepClock
        # (a) The fold's final processing (the nudges) outlives the budget: the project is not
        # accepted, on the roll-up and on the agent's route.
        for route, expected in (('/v1/scores?days=30', [self.alpha, self.beta]),
                                ('/v1/agents/%s/scores?days=30' % self.a_id, [self.alpha])):
            clock, real_nudges = StepClock(), agent_scores._score_nudges

            def slow_nudges(fold):
                clock.advance(16.0)
                return real_nudges(fold)
            with mock.patch.object(time, 'monotonic', clock), \
                    mock.patch.object(agent_scores, '_score_nudges', slow_nudges):
                res = self.request('GET', route, token=self.alex)
            self.assertEqual(200, res.status, res.data)
            self.assertEqual([], res.data['projects'], (route, res.data))
            self.assertEqual([{'project': pid, 'reason': 'budget_exceeded'} for pid in expected],
                             res.data['unavailable'], (route, res.data))
            self.assertTrue(res.data['partial'], route)
        # (b) A 16 s final host question: it is asked within what is left of the budget, and the
        # project whose question outlived the budget is not accepted.
        self._host_document(self.carol_id)
        clock, real_host = StepClock(), self.backend.host_coordination

        def slow_host(project_id, fresh=False, timeout=None):
            answer = real_host(project_id, fresh=fresh, timeout=timeout)
            if fresh:
                clock.advance(16.0)
            return answer
        with mock.patch.object(self.backend, 'host_coordination', slow_host), \
                mock.patch.object(time, 'monotonic', clock):
            res = self.request('GET', '/v1/scores?days=30', token=self.carol)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual((self.alpha, True, 15.0), self.host_asks[-1], self.host_asks)
        self.assertEqual([], res.data['projects'])
        self.assertEqual([{'project': self.alpha, 'reason': 'budget_exceeded'}], res.data['unavailable'])
        self.assertTrue(res.data['partial'])
        # (c) The clock runs out under the final lock itself (the wait for it, the live
        # candidates): nothing kept after that point is accepted.
        clock, real_candidates, calls = StepClock(), http_service.ApiHandler._live_scores_candidates_locked, []

        def slow_candidates(handler, *args, **kwargs):
            calls.append(True)
            answer = real_candidates(handler, *args, **kwargs)
            if len(calls) == 2:          # the one under the final lock
                clock.advance(16.0)
            return answer
        with mock.patch.object(http_service.ApiHandler, '_live_scores_candidates_locked', slow_candidates), \
                mock.patch.object(time, 'monotonic', clock):
            res = self.request('GET', '/v1/scores?days=30', token=self.alex)
        self.assertEqual([True, True], calls)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([], res.data['projects'])
        self.assertEqual([{'project': self.alpha, 'reason': 'budget_exceeded'},
                          {'project': self.beta, 'reason': 'budget_exceeded'}], res.data['unavailable'])
        self.assertTrue(res.data['partial'])

    def test_the_endpoint_call_is_given_what_is_left_after_the_save_before_it(self):
        # Review item 3 (r3): the backend captured a RELATIVE timeout before the synchronous
        # authority save, so a 12 s save still sent the process with 15 s (27 s in all). The
        # absolute deadline travels into the call: the save waits for no more than what is left,
        # what is left is computed again at the moment of the send, and a request whose deadline
        # has passed is not sent at all.
        from test_agent_scores import StepClock
        backend = http_service.EndpointBackend(sys.executable, '/nonexistent/endpoint', str(self.tmp_path),
                                               service=self.service)
        report = agent_scores.compute_scores([], now=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc), days=30)
        reply = {'returncode': 0, 'server_time': '2026-12-04T12:00:00Z', 'stdout': json.dumps(report), 'stderr': ''}
        # A canonical project the endpoint backend serves (the fixture's own are `proj_` records).
        with self.service.store.lock:
            self.service.state['projects']['canon'] = {
                'id': 'canon', 'name': 'Canon', 'created_by': self.alex_id,
                'created_at': '2026-12-04T12:00:00Z', 'archived': False, 'registered_by': True}
        principal, args = self.service.authenticate(self.alex), ['--days', '30', '--limit', '100', '--offset', '0']

        def read(save_seconds, save=None):
            """One read whose authority save takes ``save_seconds``: (what came back, the
            launches (time given, fold budget), the save waits)."""
            clock, launches, waits = StepClock(), [], []
            real_save = save or self.service.store.save

            def slow_save(wait=60.0):
                waits.append(wait)
                clock.advance(save_seconds)
                return real_save()

            def launched(argv, **kwargs):
                launches.append((kwargs.get('timeout'), json.loads(kwargs['input']).get('budget_seconds')))
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(reply), stderr='')
            self.service.store.unsaved_since = 1.0
            try:
                with mock.patch.object(self.service.store, 'save', slow_save), \
                        mock.patch.object(subprocess, 'run', launched), \
                        mock.patch.object(time, 'monotonic', clock):
                    try:
                        outcome = backend.scores_read('canon', principal, args, self.a_actor, 'all',
                                                      budget_seconds=15)
                    except agent_scores.ScoresBudgetExceeded as err:
                        outcome = err
            finally:
                self.service.store.unsaved_since = None
            return outcome, launches, waits

        # A 12 s save: the save waits for no more than the 15 s left, and the process is given
        # the 3 s left at the moment it is sent, as its time and as the fold's budget.
        accepted, launches, waits = read(12.0)
        self.assertEqual([], accepted['by_lane'])
        self.assertEqual([15.0], waits)
        self.assertEqual([(3.0, 3.0)], launches)
        # A 16 s save: the budget is gone, nothing is sent, and the read fails as the budget's.
        refused, launches, waits = read(16.0)
        self.assertIsInstance(refused, agent_scores.ScoresBudgetExceeded)
        self.assertEqual([15.0], waits)
        self.assertEqual([], launches)
        # A save that cannot be had at all: the same refusal once the budget is gone, nothing sent.

        def stuck():
            raise TimeoutError('Timed out waiting for the lock')
        refused, launches, waits = read(16.0, save=stuck)
        self.assertIsInstance(refused, agent_scores.ScoresBudgetExceeded)
        self.assertEqual([15.0], waits)
        self.assertEqual([], launches)


class ReviewR5Pins(ScoresFixture):
    """The pins of the Slice 1 r4 review (r5); each one fails on r4's code.

    A void written by an agent that holds a coordinator grant is accepted AND honoured by every
    scores read, the grant being judged live (``http_authority.agent_grant_effective``) at the
    write and at each read, as a person's membership is; the capability the route asks the
    endpoint for, for a score write, is one the endpoint's web authority table accepts for it;
    and the per-agent route accepts nothing once the deadline has passed under its final lock.
    """

    #: A lane whose one delivery was assessed 0 held / 2 refuted, and the same lane after that
    #: assessment was voided: (did not match, voided, unassessed).
    ASSESSED, VOIDED = (2, 0, 0), (0, 1, 1)

    def setUp(self):
        super().setUp()
        self.a1_id, self.a1_secret, a1 = self.agent_secret(
            self.alex, name='Alex-One', tool='claude-code', model='glm-5.4', projects=[self.alpha])
        self.a1_actor = a1['agent']['actor']
        self.a2_id, self.a2_secret, a2 = self.agent_secret(
            self.alex, name='Alex-Two', tool='claude-code', model='claude-opus-5-5', projects=[self.alpha])
        self.a2_actor = a2['agent']['actor']
        self.b1_id, self.b1_secret, b1 = self.agent_secret(
            self.blair, name='Blair-One', tool='codex', model='claude-sonnet-5-5', projects=[self.alpha])
        # One delivery of each of Alex's agents, on its own task.
        self.deliveries = {}
        for index, (secret, actor, model) in enumerate(((self.a1_secret, self.a1_actor, 'glm-5.4'),
                                                        (self.a2_secret, self.a2_actor, 'claude-opus-5-5'))):
            tid = self.create_task(self.alex, self.alpha, 'Scored %d' % index).data['id']
            cid = self._deliver(secret, self.alpha, tid, op_id='op-r5-000%d' % index,
                                declared_model=model, declared_tool='claude-code')['contribution']['id']
            self.deliveries[actor] = (tid, cid)

    def _grant(self, aid, granted):
        """The owner of Alpha gives, or takes back, ``aid``'s coordinator grant there."""
        res = self.request('PUT' if granted else 'DELETE', '/v1/projects/%s/agents/%s/coordinator' % (self.alpha, aid),
                           {} if granted else None, token=self.alex)
        self.assertEqual(200, res.status, res.data)

    def _assess(self, subject_actor, op_id):
        """Blair, independent of Alex's agents, records 0 held and 2 refuted on the lane's delivery."""
        tid, cid = self.deliveries[subject_actor]
        res = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, tid), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': op_id,
            'subject_actor': subject_actor, 'subject_comment_id': cid, 'subject_role': 'builder',
            'claims_held': 0, 'claims_refuted': 2,
        }, token=self.blair, key=op_id)
        self.assertEqual(201, res.status, res.data)
        return res.data['comment_id']

    def _void(self, token, subject_actor, target, op_id):
        tid = self.deliveries[subject_actor][0]
        return self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.alpha, tid), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': op_id,
            'target_comment_id': target, 'reason': 'checked again by a coordinator',
        }, token=token, key=op_id)

    def _totals(self, lane_actor, *readers):
        """The lane's (did not match, voided, unassessed) as each reader sees it."""
        seen = []
        for token in readers:
            res = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=token)
            self.assertEqual(200, res.status, res.data)
            totals = {r['actor']: r for r in res.data['by_lane']}[lane_actor]['honest_totals']
            seen.append((totals['claims_did_not_match'], totals['assessments_voided'],
                         totals['unassessed_count']))
        return seen

    def test_a_granted_agents_void_is_honoured_by_every_read(self):
        # Review item 1 (r4; present since r1): the write path accepted the granted agent's void
        # (201) and every read ignored it, the fold's may-void set being built from a key nothing
        # writes rather than from the grants.
        target = self._assess(self.a1_actor, 'assess-r5-1')
        self.assertEqual([self.ASSESSED], self._totals(self.a1_actor, self.alex))
        self._grant(self.a2_id, True)
        done = self._void(self.a2_secret, self.a1_actor, target, 'void-r5-1')
        self.assertEqual(201, done.status, done.data)
        # The owner, the superuser and the granted agent itself (which reads scope all) fold it.
        self.assertEqual([self.VOIDED] * 3, self._totals(self.a1_actor, self.alex, self.admin, self.a2_secret))
        # The grant admits nobody else: an agent without it is refused and nothing moves.
        refused = self._void(self.b1_secret, self.a1_actor, target, 'void-r5-2')
        self.assertEqual(403, refused.status, refused.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))

    def test_the_grant_is_judged_live_at_the_write_and_never_again_at_a_read(self):
        # Slice 1 r5 judged the grant live at every read; kittrial-5bb.669 fixes a void's validity
        # when the void is made: the WRITE needs the live grant, and no grant, role, account or key
        # afterwards moves the void that was written, nor does a new one restore anything.
        target = self._assess(self.a1_actor, 'assess-r5-live-1')
        self._grant(self.a2_id, True)
        done = self._void(self.a2_secret, self.a1_actor, target, 'void-r5-live-1')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        # Revoked: the standing ends at the next WRITE, as a person's membership does; the void it
        # made stands, and the grant given again adds nothing to it.
        self._grant(self.a2_id, False)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        refused = self._void(self.a2_secret, self.a1_actor, target, 'void-r5-live-2')
        self.assertEqual(403, refused.status, refused.data)
        self._grant(self.a2_id, True)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        # The grant is capped by its owner's live role at the write: Blair, a coordinator, holds
        # one for b1; Blair lowered to a contributor, b1's NEXT void is refused, and the one it
        # made stands.
        self._set_member(self.alex, self.alpha, self.blair_id, 'coordinator')
        self._grant(self.b1_id, True)
        second = self._assess(self.a2_actor, 'assess-r5-live-3')
        done = self._void(self.b1_secret, self.a2_actor, second, 'void-r5-live-3')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))
        self._set_member(self.alex, self.alpha, self.blair_id, 'contributor')
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))
        refused = self._void(self.b1_secret, self.a2_actor, second, 'void-r5-live-3b')
        self.assertEqual(403, refused.status, refused.data)
        self._set_member(self.alex, self.alpha, self.blair_id, 'coordinator')
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))
        # A disabled agent holds nothing, grant or not: nothing more can be written in its name.
        # Disabling also revoked its credential, and re-enabling leaves it revoked
        # (http_auth.enable_agent): the old secret is then refused as any revoked credential is,
        # and the read keeps the void it made. A new secret, once the agent is enabled again,
        # carries the grant it still holds and restores nothing: the earlier void was never gone.
        patched = self.request('PATCH', '/v1/agents/%s' % self.a2_id, {'enabled': False}, token=self.alex)
        self.assertEqual(200, patched.status, patched.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        refused = self._void(self.a2_secret, self.a1_actor, target, 'void-r5-live-4')
        self.assertEqual(401, refused.status, refused.data)
        patched = self.request('PATCH', '/v1/agents/%s' % self.a2_id, {'enabled': True}, token=self.alex)
        self.assertEqual(200, patched.status, patched.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        issued = self.request('POST', '/v1/agents/%s/credentials' % self.a2_id, {}, token=self.alex)
        self.assertEqual(201, issued.status, issued.data)
        a2_again = issued.data['credential']['secret']
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, a2_again))
        done = self._void(a2_again, self.a1_actor, target, 'void-r5-live-5')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, a2_again))

    def test_the_per_agent_route_accepts_nothing_once_the_deadline_has_passed_under_its_final_lock(self):
        # Review item 2 (r4): r4 added the look to the per-agent route and shipped no pin for it,
        # so a mutant deleting it survived. The clock runs out under the final lock: the agent's
        # one project is not accepted.
        from test_agent_scores import StepClock
        clock, real_candidates, calls = StepClock(), http_service.ApiHandler._live_scores_candidates_locked, []

        def slow_candidates(handler, *args, **kwargs):
            calls.append(kwargs.get('agent_id'))
            answer = real_candidates(handler, *args, **kwargs)
            if len(calls) == 2:          # the one under the final lock
                clock.advance(16.0)
            return answer
        with mock.patch.object(http_service.ApiHandler, '_live_scores_candidates_locked', slow_candidates), \
                mock.patch.object(time, 'monotonic', clock):
            res = self.request('GET', '/v1/agents/%s/scores?days=30' % self.a1_id, token=self.alex)
        self.assertEqual([self.a1_id, self.a1_id], calls)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([{'project': self.alpha, 'reason': 'budget_exceeded'}], res.data['unavailable'])
        self.assertTrue(res.data['partial'])
        self.assertEqual([], res.data['by_lane'])
        # In time, the same read keeps the project.
        res = self.request('GET', '/v1/agents/%s/scores?days=30' % self.a1_id, token=self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual((self.a1_actor, 1), (res.data['actor'], res.data['by_lane'][0]['rounds']['tasks_delivered']))
        self.assertEqual([], res.data['unavailable'])

    def test_the_capability_the_route_asks_the_endpoint_for_a_score_write_is_one_its_table_accepts(self):
        # The service sends a live-authority descriptor naming the capability it asked for, and
        # the endpoint refuses the request unless its web authority table names that capability
        # for this operation. For ``scores`` the table named only the read, so through the
        # endpoint backend no assessment and no void could be written at all (r4): by an agent,
        # an owner or a coordinator, whichever of the three write capabilities the route chose.
        import http_authority
        config = http_authority.AuthorityConfig(str(self.tmp_path / 'authority.json'))
        asked, real = [], self.backend.invoke

        def invoke(route, principal, project_id, payload, key, **options):
            asked.append((route, payload['operation'], options.get('capability')))
            return real(route, principal, project_id, payload, key, **options)
        with mock.patch.object(self.backend, 'invoke', side_effect=invoke):
            target = self._assess(self.a1_actor, 'assess-r5-table-1')
        # An agent with the grant, an owner and a coordinator by role each void it; the route asks
        # the endpoint for the first of its three write standings each one holds.
        self._grant(self.a2_id, True)
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')
        for index, token in enumerate((self.a2_secret, self.alex, self.carol)):
            with mock.patch.object(self.backend, 'invoke', side_effect=invoke):
                res = self._void(token, self.a1_actor, target, 'void-r5-table-%d' % index)
            self.assertEqual(201, res.status, res.data)
        tid = self.deliveries[self.a1_actor][0]
        self.assertEqual([('scores.assessments.add', 'record-claim-check')]
                         + [('scores.assessments.add', 'void-claim-check')] * 3,
                         [(route, operation) for route, operation, _ in asked])
        for (_route, operation, capability), sub in zip(asked, ('assess', 'void', 'void', 'void')):
            with self.subTest(operation=operation, capability=capability):
                # The route chose one of the three standings it accepts for a score write ...
                self.assertIn(capability, (http_authority.CAP_REVIEWS, http_authority.CAP_COORDINATE,
                                          http_authority.CAP_APPROVE))
                # ... and the endpoint is asked for this operation under a descriptor naming it.
                request = {'project': self.alpha, 'action': 'scores', 'args': [sub, tid, '@attachment:0'],
                           'authority': {'project': self.alpha, 'capability': capability}}
                denial = http_authority.block_mismatch_denial(request, config)
                self.assertIsNone(denial, (operation, capability, denial))


def without_inherited_tests(cls):
    """A pin class that borrows an older one's fixture does not run its tests a second time."""
    for name in dir(cls):
        if name.startswith('test_') and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


@without_inherited_tests
class ReviewR6Pins(ReviewR5Pins):
    """The pins of the Slice 1 r5 review (r6); each one fails on the trial merge (r5's code).

    * MUST-1: a void by a caller who is not the assessor is written only when the LIVE caller
      holds ``coordinate`` (or is a host operator). On r5 both write paths credited every owner,
      coordinator and superuser of the project by NAME, so the owner's worker credential -- which
      writes under the owner's account id, under a label or without one -- was taken for the
      owner and voided another party's assessment; and the fold compared a void's author as a
      party (the label dropped), so a record written under the owner's label counted as the
      owner's own.
    * SHOULD: a disabled owner, coordinator or superuser has no standing to void, judged live at
      every read.
    * MUST-2: on the endpoint backend the per-agent route sent the AGENT's actor, which the
      endpoint judges against the caller's own descriptor and refuses; it now sends the caller's
      own actor and folds the agent's lane alone.
    """

    #: A canonical project on a runtime root the real endpoint serves.
    PP = 'pp'

    def _worker(self, project=None, **body):
        """A worker credential the owner issues for ``project``, backed by the owner's own account."""
        res = self.request('POST', '/v1/projects/%s/worker-credentials' % (project or self.alpha),
                           dict({'label': 'worker', 'scopes': ['reviews']}, **body), token=self.alex)
        self.assertEqual(201, res.status, res.data)
        return res.data['credential']

    def _void_as(self, token, project, tid, target, op_id, actor=None):
        """``void-claim-check`` on ``target``, optionally under a named actor."""
        body = {'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': op_id,
                'target_comment_id': target, 'reason': 'checked again'}
        if actor is not None:
            body['actor'] = actor
        return self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (project, tid),
                            body, token=token, key=op_id)

    def _lane_totals(self, project, lane_actor, *readers):
        """The lane's (did not match, voided, unassessed) in ``project`` as each reader sees it."""
        seen = []
        for token in readers:
            res = self.request('GET', '/v1/projects/%s/scores?days=30' % project, token=token)
            self.assertEqual(200, res.status, res.data)
            totals = {r['actor']: r for r in res.data['by_lane']}[lane_actor]['honest_totals']
            seen.append((totals['claims_did_not_match'], totals['assessments_voided'],
                         totals['unassessed_count']))
        return seen

    def _account(self, uid, **fields):
        with self.service.store.lock:
            self.service.state['users'][uid].update(fields)

    def test_an_owners_worker_credential_voids_nobody_elses_assessment(self):
        # MUST-1, the in-process write path. On r5 the write path credited every owner, coordinator
        # and superuser of the project by name, and a worker credential writes under its issuer's
        # account id (under a label, or without one): the owner's worker was taken for the owner.
        labelled, plain = (self._worker(actor='%s/worker1' % self.alex_id), self._worker())
        target = self._assess(self.a1_actor, 'assess-r6-1')
        self.assertEqual([self.ASSESSED], self._totals(self.a1_actor, self.alex))
        tid = self.deliveries[self.a1_actor][0]
        for index, (credential, actor) in enumerate(((labelled, None), (labelled, '%s/worker1' % self.alex_id),
                                                     (plain, None))):
            with self.subTest(actor=actor):
                refused = self._void_as(credential['secret'], self.alpha, tid, target, 'void-r6-1-%d' % index,
                                        actor=actor)
                self.assertEqual(403, refused.status, refused.data)
                self.assertIn('only the assessor or a coordinator', refused.data['error']['message'])
        self.assertEqual([self.ASSESSED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        # The owner's own session still voids it, and every read folds that.
        done = self._void(self.alex, self.a1_actor, target, 'void-r6-1-owner')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))

    def test_a_void_under_an_accounts_label_is_never_folded_as_the_accounts(self):
        # MUST-1, the fold. A record whose author is the owner's account id under a label was
        # written by a worker credential of the owner's, never by the owner (r6 pins the write);
        # r5 compared it as a party, the label dropped, so it voided as the owner's own record.
        from requirements import canonical_bytes
        from reserved_comments import SCORE_ASSESSMENT_VOID_PREFIX
        target = self._assess(self.a1_actor, 'assess-r6-2')
        tid = self.deliveries[self.a1_actor][0]
        real_rows = self.backend._score_rows

        def rows_with_void(author):
            def rows(pid):
                found = [dict(row) for row in real_rows(pid)]
                if pid != self.alpha:
                    return found
                row = next(row for row in found if row['id'] == tid)
                body = {'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'planted-r6-2',
                        'task': tid, 'target_comment_id': target, 'reason': 'planted'}
                row['comments'] = list(row['comments']) + [{
                    'id': 'planted-r6-2', 'author': author,
                    'created_at': datetime.fromtimestamp(self.service._now(), tz=timezone.utc).strftime(
                        '%Y-%m-%dT%H:%M:%SZ'),
                    'text': SCORE_ASSESSMENT_VOID_PREFIX + canonical_bytes(body).decode('utf-8')}]
                return found
            return rows
        with mock.patch.object(self.backend, '_score_rows', side_effect=rows_with_void('%s/worker1' % self.alex_id)):
            self.assertEqual([self.ASSESSED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        with mock.patch.object(self.backend, '_score_rows', side_effect=rows_with_void(self.alex_id)):
            self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))

    def test_a_disabled_owner_coordinator_or_superuser_has_no_standing_to_void(self):
        # SHOULD (r5 review). r5's may-void set named every owner, coordinator and superuser of
        # the project whatever the state of their account, so the void of an account that was
        # disabled afterwards kept voiding. The standing is judged live at the WRITE, as an
        # agent's grant is, and a disabled account's session is refused before any write. A void
        # written while the account stood keeps its validity when the account is disabled
        # afterwards (kittrial-5bb.669): the account's lifetime does not move scores.
        # A coordinator by role.
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')
        target = self._assess(self.a1_actor, 'assess-r6-3-coordinator')
        done = self._void(self.carol, self.a1_actor, target, 'void-r6-3-coordinator')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        self._account(self.carol_id, disabled=True)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        refused = self._void(self.carol, self.a1_actor, target, 'void-r6-3-coordinator-2')
        self.assertEqual(401, refused.status, refused.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        self._account(self.carol_id, disabled=False)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        # The owner (read by the superuser while the owner's own session is refused).
        target = self._assess(self.a2_actor, 'assess-r6-3-owner')
        done = self._void(self.alex, self.a2_actor, target, 'void-r6-3-owner')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.admin))
        self._account(self.alex_id, disabled=True)
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.admin))
        refused = self._void(self.alex, self.a2_actor, target, 'void-r6-3-owner-2')
        self.assertEqual(401, refused.status, refused.data)
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.admin))
        self._account(self.alex_id, disabled=False)
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.admin))
        # A superuser who is no member of the project.
        a3_id, a3_secret, a3 = self.agent_secret(
            self.alex, name='Alex-Three', tool='claude-code', model='glm-5.4', projects=[self.alpha])
        tid = self.create_task(self.alex, self.alpha, 'Scored 3').data['id']
        self.deliveries[a3['agent']['actor']] = (
            tid, self._deliver(a3_secret, self.alpha, tid, op_id='op-r6-3-0003', declared_model='glm-5.4',
                               declared_tool='claude-code')['contribution']['id'])
        self._account(self.dave_id, superuser=True)
        target = self._assess(a3['agent']['actor'], 'assess-r6-3-superuser')
        done = self._void(self.dave, a3['agent']['actor'], target, 'void-r6-3-superuser')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(a3['agent']['actor'], self.alex))
        self._account(self.dave_id, disabled=True)
        self.assertEqual([self.VOIDED], self._totals(a3['agent']['actor'], self.alex))
        refused = self._void(self.dave, a3['agent']['actor'], target, 'void-r6-3-superuser-2')
        self.assertEqual(401, refused.status, refused.data)
        self.assertEqual([self.VOIDED], self._totals(a3['agent']['actor'], self.alex))
        self._account(self.dave_id, disabled=False)
        self.assertEqual([self.VOIDED], self._totals(a3['agent']['actor'], self.alex))

    def _pp(self):
        """A canonical project on a runtime root the real endpoint serves: registered by the
        superuser, Alex its owner, Blair a contributor and Carol a coordinator, one agent of
        Alex's with one delivery there and Blair's assessment of it, and two worker credentials
        of Alex's for it (under a label, and without one), issued while the in-process backend
        still serves. Returns ``(agent id, agent actor, task id, assessment id)``."""
        registered = self.request('POST', '/v1/projects', {'project_id': self.PP, 'name': 'PP'}, token=self.admin)
        self.assertIn(registered.status, (200, 201, 409), registered.data)
        for uid, role in ((self.alex_id, 'owner'), (self.blair_id, 'contributor'), (self.carol_id, 'coordinator')):
            self._set_member(self.admin, self.PP, uid, role)
        aid, secret, created = self.agent_secret(
            self.alex, name='Alex-PP', tool='claude-code', model='glm-5.4', projects=[self.PP])
        actor = created['agent']['actor']
        tid = self.create_task(self.alex, self.PP, 'Scored in PP').data['id']
        cid = self._deliver(secret, self.PP, tid, op_id='op-r6-pp-0001', declared_model='glm-5.4',
                            declared_tool='claude-code')['contribution']['id']
        assessed = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.PP, tid), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'assess-r6-pp-1',
            'subject_actor': actor, 'subject_comment_id': cid, 'subject_role': 'builder',
            'claims_held': 0, 'claims_refuted': 2,
        }, token=self.blair, key='assess-r6-pp-1')
        self.assertEqual(201, assessed.status, assessed.data)
        self.pp_labelled = self._worker(self.PP, actor='%s/worker1' % self.alex_id)
        self.pp_plain = self._worker(self.PP)
        # The issue route through the endpoint backend reads the tracker once and keeps the
        # outcome on the credential (``actor_rows_checked``); this one was issued in process,
        # where no tracker is read, and the stub tracker is no tracker to judge a name by.
        with self.service.store.lock:
            self.service.state['credentials'][self.pp_labelled['id']]['actor_rows_checked'] = True
        return aid, actor, tid, assessed.data['comment_id']

    def _endpoint_stack(self, rows):
        """The web service on the endpoint backend: the real ``endpoint.py`` runs in place of the
        process the service would launch, with ``rows`` as the tracker's export (the stub of
        tests/test_scores_endpoint_authority.py). Returns ``(requests, tracker)``: every request
        the service sent, and the stub, whose ``written`` counts the comments it took."""
        import subprocess
        import endpoint as endpoint_module
        from test_scores_endpoint_authority import WriteTracker
        rt = self.tmp_path / 'rt'
        (rt / 'projects' / self.PP / '.beads').mkdir(parents=True)
        (rt / 'projects' / self.PP / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (rt / 'bin').mkdir()
        (rt / 'deployment.private.json').write_text(json.dumps({'password': 'x', 'operators': []}), encoding='utf-8')
        tracker = WriteTracker()
        tracker.rows[:] = [dict(row) for row in rows]
        requests = []

        def run(argv, *args, **options):
            if argv[1] == str(ROOT / 'endpoint.py'):
                # What endpoint.main() makes of the request: the answer envelope, or the refusal.
                requests.append(json.loads(options['input']))
                config = endpoint_module.AuthorityConfig(
                    argv[argv.index('--authority-store') + 1], argv[argv.index('--authority-lock') + 1],
                    argv[argv.index('--service-namespace') + 1], 150)
                try:
                    answer = endpoint_module.execute(rt, requests[-1], authority_config=config,
                                                     require_authority='--require-authority' in argv)
                except subprocess.TimeoutExpired:
                    answer = {'returncode': 124, 'stdout': '',
                              'stderr': 'Command timed out; mutation outcome may be uncertain. Inspect state before retrying.\n'}
                except TimeoutError as waited:
                    answer = {'returncode': 75, 'stdout': '',
                              'stderr': 'Busy: %s. Nothing was done; try again shortly.\n' % waited}
                except Exception as error:
                    answer = {'returncode': 2, 'stdout': '', 'stderr': '%s: %s\n' % (type(error).__name__, error)}
                return subprocess.CompletedProcess(argv, 0, json.dumps(answer), '')
            return tracker.run(argv, **options)         # bd, in the service or in the endpoint: the stub tracker
        for patcher in (mock.patch.object(subprocess, 'run', run), mock.patch.object(endpoint_module.native, 'run', tracker.run)):
            patcher.start()
            self.addCleanup(patcher.stop)
        handler = self.httpd.RequestHandlerClass
        self.addCleanup(setattr, handler, 'backend', handler.backend)
        handler.backend = http_service.EndpointBackend(sys.executable, str(ROOT / 'endpoint.py'), str(rt),
                                                       service=self.service)
        return requests, tracker

    @POSIX
    def test_the_per_agent_route_folds_the_agents_lane_through_the_endpoint_under_the_callers_own_actor(self):
        # MUST-2 (r5 review). The route sent the AGENT's actor to the endpoint, which judges an
        # HTTP-shaped actor against the caller's own live descriptor and refuses it: on the
        # endpoint backend every per-agent read answered an empty board, the project ``forbidden``.
        aid, actor, tid, target = self._pp()
        requests, tracker = self._endpoint_stack(self.backend._score_rows(self.PP))
        res = self.request('GET', '/v1/agents/%s/scores?days=30' % aid, token=self.alex)
        # What the route sent, taken before the lane read below sends its own request: the caller's
        # own actor, the agent's lane, and the agent's lane alone in the own set (never the caller's).
        sent = [request for request in requests if request.get('action') == 'scores']
        self.assertEqual(1, len(sent))
        sent = sent[0]
        self.assertEqual(200, res.status, res.data)
        self.assertEqual([], res.data['unavailable'], res.data)
        self.assertFalse(res.data['partial'])
        self.assertEqual([(actor, 1)], [(row['actor'], row['rounds']['tasks_delivered']) for row in res.data['by_lane']])
        self.assertEqual((self.PP, self.alex_id, [actor]), (sent['project'], sent['actor'], sent['own_actors']))
        self.assertEqual(['--lane', actor], sent['args'][-2:])
        self.assertEqual(self.ASSESSED, self._lane_totals(self.PP, actor, self.alex)[0])
        # MUST-1 on the endpoint backend: the owner's worker credentials void nobody's assessment
        # and nothing is written; the owner's own session does.
        written = tracker.written
        for index, (credential, named) in enumerate((
                (self.pp_labelled, None), (self.pp_labelled, '%s/worker1' % self.alex_id), (self.pp_plain, None))):
            with self.subTest(actor=named):
                refused = self._void_as(credential['secret'], self.PP, tid, target, 'void-r6-pp-%d' % index,
                                        actor=named)
                self.assertEqual(403, refused.status, refused.data)
        self.assertEqual(written, tracker.written)
        self.assertEqual(self.ASSESSED, self._lane_totals(self.PP, actor, self.alex)[0])
        done = self._void_as(self.alex, self.PP, tid, target, 'void-r6-pp-owner')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual(written + 1, tracker.written)
        self.assertEqual(self.VOIDED, self._lane_totals(self.PP, actor, self.alex)[0])

    def test_a_worker_credential_without_an_actor_still_reads_its_issuers_lane(self):
        # r6's fold takes the own set as the caller computed it (the per-agent route must not
        # have the caller added), so every caller's set has to carry the actor it reads as. The
        # project routes compute it as agent_own_actors; a worker credential issued without an
        # actor is read as its issuer's account (the principal's actor defaults to the account),
        # and that is the lane it gets: neither form of the owner's worker loses it.
        tid = self.create_task(self.alex, self.alpha, 'Scored by Alex').data['id']
        self._deliver(self.alex, self.alpha, tid, op_id='op-r6-own-0001')
        plain, labelled = self._worker(), self._worker(actor='%s/worker1' % self.alex_id)
        for name, token in (('plain', plain['secret']), ('labelled', labelled['secret'])):
            with self.subTest(credential=name):
                res = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=token)
                self.assertEqual(200, res.status, res.data)
                self.assertEqual('own', res.data['scope'])
                self.assertEqual([(self.alex_id, 1)], [
                    (row['actor'], row['rounds']['tasks_delivered']) for row in res.data['by_lane']])

    @POSIX
    def test_a_worker_credential_without_an_actor_reads_its_issuers_lane_through_the_endpoint(self):
        # The same on the endpoint backend: the set the route sends is the issuer's lane and
        # the fold answers that lane.
        aid, actor, tid, target = self._pp()
        own = self.create_task(self.alex, self.PP, 'Delivered by Alex').data['id']
        self._deliver(self.alex, self.PP, own, op_id='op-r6-own-pp-0001')
        requests, tracker = self._endpoint_stack(self.backend._score_rows(self.PP))
        res = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.pp_plain['secret'])
        sent = [request for request in requests if request.get('action') == 'scores']
        self.assertEqual(1, len(sent))
        self.assertEqual(200, res.status, res.data)
        self.assertEqual('own', res.data['scope'])
        self.assertEqual((self.PP, self.alex_id, [self.alex_id]),
                         (sent[0]['project'], sent[0]['actor'], sent[0]['own_actors']))
        self.assertEqual([(self.alex_id, 1)], [
            (row['actor'], row['rounds']['tasks_delivered']) for row in res.data['by_lane']])


@without_inherited_tests
class ReviewR7Pins(ReviewR6Pins):
    """The pins of Opus's r5 review (r7): the SHOULDs that were tests alone.

    A coordinator grant lives with the project (``coordinator_grants[project][agent]``): the same
    agent, granted in another project alone, has no standing to void in this one, by the write and
    in the fold; and a grant taken back here stops at the next read while the other one stands.
    """

    def test_a_grant_in_another_project_alone_gives_no_standing_in_this_one(self):
        import http_authority
        # Beta is Blair's, with Alex a contributor there. Alex is raised to coordinator so that an
        # agent of Alex's may hold a grant there at all (a grant is capped by its account's role),
        # the agent is registered for Beta too, and Blair, Beta's owner, grants it there.
        self._set_member(self.blair, self.beta, self.alex_id, 'coordinator')
        widened = self.request('PATCH', '/v1/agents/%s' % self.a2_id, {'projects': [self.alpha, self.beta]},
                               token=self.alex)
        self.assertEqual(200, widened.status, widened.data)
        granted = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.beta, self.a2_id),
                               {}, token=self.blair)
        self.assertEqual(200, granted.status, granted.data)

        def granted_in_beta():
            with self.service.store.lock:
                record = http_authority.coordinator_grant(self.service.state, self.beta, self.a2_id)
                effective = http_authority.agent_grant_effective(
                    self.service.state, self.a2_id, self.beta, self.service._expiry_now(), self.service._raw_now())
            return (record or {}).get('granted_by'), effective

        self.assertEqual((self.blair_id, True), granted_in_beta())
        # In effect there, and nothing here: the write is refused and the assessment stands.
        target = self._assess(self.a1_actor, 'assess-r7-1')
        refused = self._void(self.a2_secret, self.a1_actor, target, 'void-r7-1-a')
        self.assertEqual(403, refused.status, refused.data)
        self.assertEqual([self.ASSESSED], self._totals(self.a1_actor, self.alex))
        # Granted in Alpha as well, the agent voids, and every read folds it.
        self._grant(self.a2_id, True)
        done = self._void(self.a2_secret, self.a1_actor, target, 'void-r7-1-b')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        # Taken back in Alpha alone, Beta's grant untouched and still in effect: the record the
        # Alpha grant made stands (its evidence is Alpha's, fixed when it was written:
        # kittrial-5bb.669), and the next write in Alpha is refused.
        self._grant(self.a2_id, False)
        self.assertEqual((self.blair_id, True), granted_in_beta())
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        refused = self._void(self.a2_secret, self.a1_actor, target, 'void-r7-1-c')
        self.assertEqual(403, refused.status, refused.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))


@without_inherited_tests
class BriefWarmReadOnTheEndpointBackend(ReviewR7Pins):
    """The brief's warm snapshot on the endpoint backend (Slice 2 on Slice 1 r8): the service
    hands the brief exactly what the endpoint's own scores read left in the project's cache
    file, judged as that read would judge it now (the tracker's generation, the authority
    context the service holds, the time bucket), and nothing else."""

    @POSIX
    def test_the_brief_is_served_the_snapshot_the_endpoint_scores_read_left_and_nothing_else(self):
        import agent_scores
        import read_cache
        import review_workflow
        from requirements import canonical_bytes
        aid, actor, tid, target = self._pp()
        # The stub tracker holds the task as a canonical row: the agent's delivery is a review
        # record the endpoint's own parsers read (the rows the in-process model synthesizes for
        # the fold are not ones its brief would accept).
        delivery = dict(schema_version=1, operation='contribute', operation_id='op-pp-s2-0001', task=tid,
                        previous=None, supersedes=None, commit=COMMIT, base_commit=BASE,
                        repository='ssh://git/example',
                        delivery=dict(kind='bundle', path='server:/rev.bundle', sha256='c' * 64),
                        summary='Delivered in PP')
        tracker_rows = [dict(id=tid, title='Scored in PP', issue_type='task', status='in_progress',
                             assignee=actor, labels=[], created_by=self.alex_id, created_at='2026-12-05T00:00:00Z',
                             comments=[dict(id='pp-delivery', author=actor, created_at='2026-12-06T00:00:00Z',
                                            text=review_workflow.PREFIX + canonical_bytes(delivery).decode())])]
        requests, tracker = self._endpoint_stack(tracker_rows)
        # The stub answers ``show`` (where the brief's task comes from) with its one base row:
        # that row is the task under test, so the brief names the agent as its assignee.
        tracker.row = dict(tracker_rows[0])
        handler = self.httpd.RequestHandlerClass
        cache_file = Path(handler.backend.root) / 'projects' / self.PP / read_cache.CACHE_DIR / agent_scores.CACHE_FILE
        # The stub tracker's metadata names no server, so its generation is asked of this stand-in,
        # moved by the test as the tracker would move it.
        patcher = mock.patch.object(read_cache, 'project_generation', return_value='a' * 32)
        generation = patcher.start()
        self.addCleanup(patcher.stop)
        # Cold: no cache directory yet, and the brief's read of the endpoint names no score (the
        # service attaches the block itself, once).
        cold = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid), token=self.alex)
        self.assertEqual(200, cold.status, cold.data)
        self.assertEqual(actor, cold.data['task'].get('assignee'))
        self.assertEqual('cold', cold.data['score_state'])
        self.assertIsNone(cold.data['assignee_score'])
        briefs = [request for request in requests if request.get('action') == 'brief']
        self.assertEqual(1, len(briefs), [request.get('action') for request in requests])
        self.assertIn('--no-scores', briefs[0]['args'])
        self.assertFalse(cache_file.exists())
        scores = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.alex)
        self.assertEqual(200, scores.status, scores.data)
        self.assertTrue(cache_file.is_file(), sorted(str(p) for p in cache_file.parent.iterdir()))
        # Warm: the snapshot that read left, under the context the service holds (the one the
        # endpoint judged under), is the brief's; the brief folds nothing and reads no scores.
        sent = len([request for request in requests if request.get('action') == 'scores'])
        warm = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid), token=self.alex)
        self.assertEqual(200, warm.status, warm.data)
        self.assertEqual('warm', warm.data['score_state'])
        self.assertIsNotNone(warm.data['assignee_score'],
                             (actor, warm.data['task'].get('assignee'),
                              [row['actor'] for row in scores.data['by_lane']], scores.data['coverage']))
        self.assertEqual('glm-5.4', warm.data['assignee_score']['model'])
        self.assertEqual(sent, len([request for request in requests if request.get('action') == 'scores']))
        # The tracker moved: the file is stale for it, as the scores route would find it.
        generation.return_value = 'b' * 32
        stale = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid), token=self.alex)
        self.assertEqual(200, stale.status, stale.data)
        self.assertEqual('cold', stale.data['score_state'])
        self.assertIsNone(stale.data['assignee_score'])
        generation.return_value = 'a' * 32
        # The registry moved: the context digest the service computes now differs from the one
        # the snapshot was judged under, so the brief is cold until a fresh scores read.
        self.agent_secret(self.alex, name='Later-PP', tool='claude-code', model='glm-5.4',
                          projects=[self.PP])
        self.assertEqual('cold', self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid),
                                              token=self.alex).data['score_state'])
        again = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.alex)
        self.assertEqual(200, again.status, again.data)
        self.assertEqual('warm', self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.PP, tid),
                                              token=self.alex).data['score_state'])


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


class BriefAndRosterScoresTests(ScoresFixture):
    """Slice 2 (plan sections 3.3, 3.4 and 7.2 M7): the roster's opt-in scores and the brief's
    warm-only score block.

    Two lanes in Alpha, each holding the task it delivered: alex's agent (glm-5.4) on t1 and
    blair's agent (claude-opus-5-5) on t2. The in-process backend stands in for the export
    cache: a ``scope='all'`` scores read leaves its warm snapshot, and ``_score_rows`` is what a
    cold read would cost (the export), so the tests count reads, exports and folds.

    The endpoint backend keys its cache file on the tracker's generation, one small query; the
    in-process backend has no tracker, so its generation IS the digest of the project's rows
    (``agent_scores.memory_signature``): a warm brief there materializes the rows once to compare
    that digest, and folds nothing and reads nothing. A caller who may see no lane, a cold
    project and a snapshot that went stale with time alone materialize nothing.
    """

    def setUp(self):
        super().setUp()
        self.a_id, self.a_secret, a = self.agent_secret(
            self.alex, name='Alpha-Worker', tool='claude-code', model='glm-5.4', projects=[self.alpha],
        )
        self.a_actor = a['agent']['actor']
        self.b_id, self.b_secret, b = self.agent_secret(
            self.blair, name='Blair-Worker', tool='codex', model='claude-opus-5-5', projects=[self.alpha],
        )
        self.b_actor = b['agent']['actor']
        self.t1 = self.create_task(self.alex, self.alpha, 'Task One').data['id']
        self.claim(self.a_secret, self.t1)
        self.c1 = self._deliver(self.a_secret, self.alpha, self.t1, op_id='op-s2-a1-0001',
                                declared_model='glm-5.4', declared_tool='claude-code')['contribution']['id']
        self.t2 = self.create_task(self.alex, self.alpha, 'Task Two').data['id']
        self.claim(self.b_secret, self.t2)
        self.c2 = self._deliver(self.b_secret, self.alpha, self.t2, op_id='op-s2-b1-0001',
                                declared_model='claude-opus-5-5', declared_tool='codex')['contribution']['id']

    def claim(self, secret, tid):
        res = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (self.alpha, tid), {}, token=secret)
        self.assertEqual(200, res.status, res.data)

    def watch_scores(self):
        """Count every scores read, every row export and every fold the backend is asked for."""
        import agent_scores
        asked = {'reads': 0, 'exports': 0, 'folds': 0}
        real_read, real_rows = self.backend.scores_read, self.backend._score_rows
        real_fold = agent_scores.compute_scores

        def read(*args, **kwargs):
            asked['reads'] += 1
            return real_read(*args, **kwargs)

        def rows(*args, **kwargs):
            asked['exports'] += 1
            return real_rows(*args, **kwargs)

        def fold(*args, **kwargs):
            asked['folds'] += 1
            return real_fold(*args, **kwargs)
        self.backend.scores_read, self.backend._score_rows = read, rows
        patcher = mock.patch.object(agent_scores, 'compute_scores', side_effect=fold)
        patcher.start()
        self.addCleanup(patcher.stop)
        return asked

    def roster(self, token, query=''):
        return self.request('GET', '/v1/projects/%s/assignment-roster%s' % (self.alpha, query), token=token)

    def brief(self, token, tid):
        return self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.alpha, tid), token=token)

    def warm(self, token=None):
        """One whole-project scores read (the owner's by default): the snapshot the brief may then use."""
        res = self.request('GET', '/v1/projects/%s/scores' % self.alpha, token=token or self.alex)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual('all', res.data['scope'])
        return res.data

    def _mutate(self, change):
        with self.service.store.lock:
            change()

    def test_roster_default_costs_nothing_and_include_scores_attaches_summaries(self):
        asked = self.watch_scores()
        plain = self.roster(self.alex)
        self.assertEqual(200, plain.status, plain.data)
        self.assertNotIn('scores_window_days', plain.data)
        actors = [item['actor'] for item in plain.data['items']]
        self.assertIn(self.a_actor, actors)
        self.assertIn(self.b_actor, actors)
        self.assertIn(self.alex_id, actors)
        for item in plain.data['items']:
            self.assertEqual(('actor', 'kind', 'name'), tuple(sorted(item)), item)
        self.assertEqual({'reads': 0, 'exports': 0, 'folds': 0}, asked)   # the default read is unchanged

        scored = self.roster(self.alex, '?include_scores=true')
        self.assertEqual(200, scored.status, scored.data)
        self.assertEqual(30, scored.data['scores_window_days'])
        self.assertEqual(actors, [item['actor'] for item in scored.data['items']])
        self.assertEqual({'reads': 1, 'exports': 1, 'folds': 1}, asked)   # one read, one export, one fold
        summaries = {item['actor']: item['score_summary'] for item in scored.data['items']}
        self.assertEqual(SUMMARY_KEYS, set(summaries[self.a_actor]))
        self.assertEqual('glm-5.4', summaries[self.a_actor]['model'])
        self.assertEqual(0, summaries[self.a_actor]['tasks_approved'])
        self.assertEqual('unassessed', summaries[self.a_actor]['honest_claims'])
        self.assertEqual('claude-opus-5-5', summaries[self.b_actor]['model'])
        # An account with no lane activity of its own has no row: null, never a row of zeros.
        self.assertIsNone(summaries[self.alex_id])
        # The caller's other fields are byte-for-byte the default read's.
        self.assertEqual(plain.data['total'], scored.data['total'])
        self.assertEqual(plain.data['note'], scored.data['note'])

    def test_roster_include_scores_value_cursor_binding_and_refusals(self):
        for value in ('maybe', 'TRUE', '2'):
            with self.subTest(include_scores=value):
                refused = self.roster(self.alex, '?include_scores=' + value)
                self.assertEqual(422, refused.status, refused.data)
                self.assertIn('include_scores', refused.data['error']['message'])
        for query in ('?include_scores=', '?include_scores=true&include_scores=false', '?scores=true'):
            with self.subTest(query=query):
                refused = self.roster(self.alex, query)
                self.assertIn(refused.status, (400, 422), refused.data)
        self.assertEqual(200, self.roster(self.alex, '?include_scores=false').status)
        self.assertEqual(200, self.roster(self.alex, '?include_scores=0').status)
        self.assertNotIn('scores_window_days', self.roster(self.alex, '?include_scores=false').data)
        # A contributor holds no CAP_COORDINATE: the roster is not theirs, scored or not.
        for query in ('', '?include_scores=true'):
            with self.subTest(query=query):
                refused = self.roster(self.blair, query)
                self.assertEqual(403, refused.status, refused.data)
        # The cursor is bound to the WHOLE query: a scored page continues as the same scored read,
        # and the unscored read's cursor is stale for it (and the other way round).
        first = self.roster(self.alex, '?limit=1&include_scores=true')
        self.assertEqual(200, first.status, first.data)
        self.assertEqual(1, len(first.data['items']))
        self.assertTrue(first.data['next_cursor'])
        second = self.request('GET', '/v1/projects/%s/assignment-roster?limit=1&include_scores=true&cursor=%s'
                              % (self.alpha, first.data['next_cursor']), token=self.alex)
        self.assertEqual(200, second.status, second.data)
        self.assertEqual(30, second.data['scores_window_days'])
        self.assertIn('score_summary', second.data['items'][0])
        self.assertNotEqual(first.data['items'][0]['actor'], second.data['items'][0]['actor'])
        stale = self.request('GET', '/v1/projects/%s/assignment-roster?limit=1&cursor=%s'
                             % (self.alpha, first.data['next_cursor']), token=self.alex)
        self.assertEqual(409, stale.status, stale.data)

    def request_changes_from_blairs_agent(self, op_id):
        """Blair's agent asks for a change on t1: the reviewer the brief then names."""
        res = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (self.alpha, self.t1), {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': op_id,
            'previous': self.c1, 'contribution': self.c1,
            'summary': 'One blocking item.',
            'items': [{'id': 'i-1', 'severity': 'blocking', 'text': 'Fix the edge case.'}],
        }, token=self.b_secret, key=op_id)
        self.assertEqual(201, res.status, res.data)

    def test_brief_scores_only_when_warm_only_for_authorized_lanes_kills_m7(self):
        asked = self.watch_scores()
        nothing = {'reads': 0, 'exports': 0, 'folds': 0}
        # Cold: no score, said as cold, and NOTHING is materialized, computed or read for the brief.
        cold = self.brief(self.alex, self.t1)
        self.assertEqual(200, cold.status, cold.data)
        self.assertEqual('cold', cold.data['score_state'])
        self.assertIsNone(cold.data['assignee_score'])
        self.assertNotIn('reviewer_score', cold.data)
        self.assertEqual(nothing, asked)
        # A named reviewer changes nothing while cold.
        self.request_changes_from_blairs_agent('op-s2-rc-0001')
        cold = self.brief(self.alex, self.t1)
        self.assertEqual('cold', cold.data['score_state'])
        self.assertIsNone(cold.data['assignee_score'])
        self.assertNotIn('reviewer_score', cold.data)
        self.assertEqual(nothing, asked)

        # Warm after one scores read: the owner (scope 'all') sees both lanes' compact scores.
        self.warm()
        self.assertEqual({'reads': 1, 'exports': 1, 'folds': 1}, asked)
        warm = self.brief(self.alex, self.t1)
        self.assertEqual(200, warm.status, warm.data)
        self.assertEqual('warm', warm.data['score_state'])
        self.assertEqual(SUMMARY_KEYS, set(warm.data['assignee_score']))
        self.assertEqual('glm-5.4', warm.data['assignee_score']['model'])
        self.assertEqual(0, warm.data['assignee_score']['tasks_approved'])
        self.assertEqual('unassessed', warm.data['assignee_score']['honest_claims'])
        self.assertEqual(SUMMARY_KEYS, set(warm.data['reviewer_score']))
        self.assertEqual('claude-opus-5-5', warm.data['reviewer_score']['model'])
        # The warm brief reads nothing and folds nothing: it pays the generation check alone (the
        # rows' digest is the in-process backend's generation).
        self.assertEqual({'reads': 1, 'exports': 2, 'folds': 1}, asked)

        # scope 'own' (blair, a contributor): another lane's score is never in the brief; the
        # reviewer IS blair's own agent, so that one is.
        own = self.brief(self.blair, self.t1)
        self.assertEqual(200, own.status, own.data)
        self.assertNotIn('assignee_score', own.data)              # alex's agent is not blair's lane
        self.assertEqual('warm', own.data['score_state'])
        self.assertEqual('claude-opus-5-5', own.data['reviewer_score']['model'])
        # blair's own task: the assignee is their own agent; nobody else is named.
        own = self.brief(self.blair, self.t2)
        self.assertEqual('warm', own.data['score_state'])
        self.assertEqual('claude-opus-5-5', own.data['assignee_score']['model'])
        self.assertNotIn('reviewer_score', own.data)
        # A worker agent reads its own lane only: its own score, never the reviewer's.
        worker = self.brief(self.a_secret, self.t1)
        self.assertEqual('warm', worker.data['score_state'])
        self.assertEqual('glm-5.4', worker.data['assignee_score']['model'])
        self.assertNotIn('reviewer_score', worker.data)
        # Each of those three briefs paid one generation check and nothing else.
        self.assertEqual({'reads': 1, 'exports': 5, 'folds': 1}, asked)
        # A viewer with no lane of their own reads a brief with no score at all, and the brief
        # costs them nothing: no snapshot is read for a caller who may see no lane.
        viewer = self.brief(self.carol, self.t1)
        self.assertEqual(200, viewer.status, viewer.data)
        for key in ('assignee_score', 'reviewer_score', 'score_state'):
            self.assertNotIn(key, viewer.data)
        self.assertEqual({'reads': 1, 'exports': 5, 'folds': 1}, asked)

        # A write the scores would see drops the warm snapshot: cold again, until a fresh read.
        # The check that found it stale is the one generation check the brief paid; no read, no fold.
        self._deliver(self.a_secret, self.alpha, self.t1, commit=COMMIT_2, op_id='op-s2-a2-0001',
                      declared_model='glm-5.4', declared_tool='claude-code')
        before_stale = dict(asked)
        stale = self.brief(self.alex, self.t1)
        self.assertEqual('cold', stale.data['score_state'])
        self.assertIsNone(stale.data['assignee_score'])
        self.assertNotIn('reviewer_score', stale.data)
        self.assertEqual({'reads': before_stale['reads'], 'exports': before_stale['exports'] + 1,
                          'folds': before_stale['folds']}, asked)
        self.warm()
        self.assertEqual(before_stale['reads'] + 1, asked['reads'])
        self.assertEqual(before_stale['exports'] + 2, asked['exports'])
        self.assertEqual(before_stale['folds'] + 1, asked['folds'])
        self.assertEqual('warm', self.brief(self.alex, self.t1).data['score_state'])

    def test_the_warm_snapshot_ends_with_time_alone_and_with_the_registry(self):
        """The brief is served only what a scores read would answer now: a snapshot that went
        stale with time alone, or one judged under another registry, is cold (the rule of the
        cache file, on the backend that keeps its report in memory)."""
        from datetime import datetime, timedelta, timezone
        self.warm()
        self.assertEqual('warm', self.brief(self.alex, self.t1).data['score_state'])
        # The time bucket: the same rows, the same registry, computed a moment past the bucket.
        signature, report = self.backend._warm_scores[(self.alpha, 30)]
        too_old = (datetime.fromtimestamp(self.service._now(), tz=timezone.utc)
                   - timedelta(seconds=agent_scores.SCORES_CACHE_TIME_BUCKET_SECONDS + 1)
                   ).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.backend._warm_scores[(self.alpha, 30)] = (signature, dict(report, generated_at=too_old))
        stale = self.brief(self.alex, self.t1)
        self.assertEqual('cold', stale.data['score_state'])
        self.assertIsNone(stale.data['assignee_score'])
        self.warm()
        # A registry write the fold reads: a new agent with a model of its own changes the
        # context digest, so the snapshot is no longer what a scores read would answer.
        self.agent_secret(self.alex, name='Later-Worker', tool='claude-code', model='glm-5.4',
                          projects=[self.alpha])
        self.assertEqual('cold', self.brief(self.alex, self.t1).data['score_state'])

    def test_the_roster_and_the_brief_answer_the_scope_in_force_after_their_read(self):
        """Slice 1 review, item 2, on the Slice 2 reads: the roster's summaries and the brief's
        block are cut under the scope in force AFTER the read they were made from, never wider
        than the one before it, and a caller who lost the project meanwhile reads the uniform 404."""
        self.warm()
        real_roster, real_warm = self.backend.scores_read, self.backend.warm_scores_read

        def demote():
            self._mutate(lambda: self.service.state['memberships'][self.alpha].__setitem__(self.alex_id, 'contributor'))

        # The roster: read under 'all' as the owner, answered as a contributor, who holds no
        # CAP_COORDINATE at all: the roster is refused, scored or not.
        def roster_read(project_id, *args, **kwargs):
            result = real_roster(project_id, *args, **kwargs)
            if project_id == self.alpha:
                demote()
            return result
        with mock.patch.object(self.backend, 'scores_read', side_effect=roster_read):
            res = self.request('GET', '/v1/projects/%s/assignment-roster?include_scores=true' % self.alpha,
                               token=self.alex)
        self.assertEqual(403, res.status, res.data)

        # The brief: the owner may see every lane before the warm read; a contributor after it may
        # see their own lanes only, and blair's agent is not one of alex's. Nothing of the block
        # answers: a narrowed caller who may see no lane reads no key at all.
        def warm_read(project_id, *args, **kwargs):
            result = real_warm(project_id, *args, **kwargs)
            if project_id == self.alpha:
                demote()
            return result
        with mock.patch.object(self.backend, 'warm_scores_read', side_effect=warm_read):
            narrowed = self.brief(self.alex, self.t2)
        self.assertEqual(200, narrowed.status, narrowed.data)
        for key in ('assignee_score', 'reviewer_score', 'score_state'):
            self.assertNotIn(key, narrowed.data)
        # The registry write ended that snapshot (the digest of the context it was judged under
        # moved): cold until a fresh read, which the superuser's scores read is.
        cold = self.brief(self.alex, self.t1)
        self.assertEqual('cold', cold.data['score_state'])
        self.warm(self.admin)
        # ... and their own agent's lane is still theirs once they are a contributor.
        own = self.brief(self.alex, self.t1)
        self.assertEqual(200, own.status, own.data)
        self.assertEqual('warm', own.data['score_state'])
        self.assertEqual('glm-5.4', own.data['assignee_score']['model'])

        # A caller who lost the project meanwhile reads the same uniform 404 as before the read.
        def warm_revoke(project_id, *args, **kwargs):
            result = real_warm(project_id, *args, **kwargs)
            if project_id == self.alpha:
                self._mutate(lambda: self.service.state['memberships'][self.alpha].pop(self.alex_id, None))
            return result
        with mock.patch.object(self.backend, 'warm_scores_read', side_effect=warm_revoke):
            gone = self.brief(self.alex, self.t1)
        self.assertEqual(404, gone.status, gone.data)
        self.assertEqual('Project not found', gone.data['error']['message'])

    def test_a_brief_read_under_own_is_answered_under_own_however_the_scope_moves_meanwhile(self):
        """The other direction of the rule above: the scope in force after the read is WIDER than
        the one it was made under. blair (a contributor: 'own') reads the brief of the task their
        own agent delivered, whose reviewer is alex's agent, and is made an owner of Alpha while
        the warm read runs; the rows were read under 'own', so the brief answers under 'own':
        alex's lane is not blair's, and the reviewer's score stays out of the block. blair's next
        brief, as an owner, carries it."""
        res = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (self.alpha, self.t2), {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'op-s2-rc-own-0001',
            'previous': self.c2, 'contribution': self.c2,
            'summary': 'One blocking item.',
            'items': [{'id': 'i-1', 'severity': 'blocking', 'text': 'Fix the edge case.'}],
        }, token=self.a_secret, key='op-s2-rc-own-0001')
        self.assertEqual(201, res.status, res.data)
        self.warm()
        own = self.brief(self.blair, self.t2)
        self.assertEqual(('warm', 'claude-opus-5-5'),
                         (own.data['score_state'], own.data['assignee_score']['model']), own.data)
        self.assertNotIn('reviewer_score', own.data)
        real_warm = self.backend.warm_scores_read

        def warm_read(project_id, *args, **kwargs):
            result = real_warm(project_id, *args, **kwargs)
            if project_id == self.alpha:
                self._mutate(lambda: self.service.state['memberships'][self.alpha].__setitem__(
                    self.blair_id, 'owner'))
            return result
        with mock.patch.object(self.backend, 'warm_scores_read', side_effect=warm_read):
            narrowed = self.brief(self.blair, self.t2)
        self.assertEqual(200, narrowed.status, narrowed.data)
        self.assertEqual('warm', narrowed.data['score_state'])
        self.assertEqual('claude-opus-5-5', narrowed.data['assignee_score']['model'])
        self.assertNotIn('reviewer_score', narrowed.data)
        # The registry write ended that snapshot: cold until a fresh read, which the owner's is.
        self.assertEqual('cold', self.brief(self.blair, self.t2).data['score_state'])
        self.warm(self.alex)
        after = self.brief(self.blair, self.t2)
        self.assertEqual(200, after.status, after.data)
        self.assertEqual(('warm', 'glm-5.4'),
                         (after.data['score_state'], after.data['reviewer_score']['model']), after.data)

    def test_brief_score_block_stays_bounded(self):
        self.request_changes_from_blairs_agent('op-s2-rc-0002')
        self.warm()
        warm = self.brief(self.alex, self.t1).data
        blocks = {key: warm[key] for key in ('assignee_score', 'reviewer_score') if key in warm}
        self.assertEqual(2, len(blocks), list(warm))
        bare = {key: value for key, value in warm.items() if key not in blocks and key != 'score_state'}
        with_score = len(json.dumps(warm, ensure_ascii=False).encode())
        without = len(json.dumps(bare, ensure_ascii=False).encode())
        # The two compact blocks together are a few hundred bytes, never a second brief.
        self.assertLess(with_score - without, 700)
        for block in blocks.values():
            self.assertLess(len(json.dumps(block, ensure_ascii=False).encode()), 400)

    def test_brief_drops_its_score_keys_first_when_the_envelope_reaches_the_cap(self):
        """M7's size half over HTTP: the kit brief's 6000-byte ceiling, on the JSON, with the score
        keys dropped first -- the reviewer's block, then the assignee's, then the state -- and
        every other key of the envelope untouched."""
        import briefing
        SCORE_KEYS = ('assignee_score', 'reviewer_score', 'score_state')

        def envelope(data):
            # generated_at is stamped after the attach, and differs per read: not part of what is measured.
            return {key: value for key, value in data.items() if key != 'generated_at'}
        self.request_changes_from_blairs_agent('op-s2-rc-0003')
        self.warm()
        warm = envelope(self.brief(self.alex, self.t1).data)
        self.assertEqual(set(SCORE_KEYS), {key for key in SCORE_KEYS if key in warm})
        bare = {key: value for key, value in warm.items() if key not in SCORE_KEYS}
        whole = len(json.dumps(warm, ensure_ascii=False).encode())
        self.assertLess(whole, briefing.BRIEF_SCORE_SIZE_CAP)
        with_assignee = len(json.dumps(dict(bare, score_state='warm', assignee_score=warm['assignee_score']),
                                       ensure_ascii=False).encode())
        state_only = len(json.dumps(dict(bare, score_state='warm'), ensure_ascii=False).encode())
        cases = (
            (whole + 1, set(SCORE_KEYS)),
            (whole - 1, {'assignee_score', 'score_state'}),
            (with_assignee - 1, {'score_state'}),
            (state_only - 1, set()),
        )
        for cap, kept in cases:
            with self.subTest(cap=cap):
                with mock.patch.object(briefing, 'BRIEF_SCORE_SIZE_CAP', cap):
                    data = envelope(self.brief(self.alex, self.t1).data)
                self.assertEqual(kept, {key for key in SCORE_KEYS if key in data})
                # What is kept is what the uncapped brief carried, and nothing else of the envelope moved.
                self.assertEqual({key: warm[key] for key in kept}, {key: data[key] for key in kept})
                self.assertEqual(bare, {key: value for key, value in data.items() if key not in kept})


if __name__ == '__main__':
    unittest.main()
