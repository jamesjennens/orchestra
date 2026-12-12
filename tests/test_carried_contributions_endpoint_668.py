"""kittrial-5bb.668 end to end: carried contributions through the REAL endpoint and real bd, and the web route.

- The setting external_builder_contributions (off by default) with independent_approval on: a listed operator who is
  the assignee carries a delivery for a listed lane; the stored record carries the LISTED vendor and model family.
- Approve: a reviewer lane of the builder's vendor is refused (nothing written); another vendor's is accepted, and the
  later gates (independent_approval_state) count it.
- C3 on both routes: a lane equal to an existing AGENT name is refused on the CLI/endpoint route (the authority
  document the forced command reads) and on the web route (accounts and agents, before the backend).
- The HTTP service's own store does not record a carried contribution.
"""
import json
import os
import secrets
import shutil
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import test_coordinator_rules_endpoint as rules  # noqa: E402
import test_http_review_fixes as fixes  # noqa: E402
import external_lanes  # noqa: E402
import review_workflow as rw  # noqa: E402

LANES = {'schema_version': 1, 'audit': [],
         'lanes': {'zcbuild': {'vendor': 'zai', 'model_family': 'glm'},
                   'glmrev': {'vendor': 'zai', 'model_family': 'glm'},
                   'agyim': {'vendor': 'google', 'model_family': 'gemini'}}}
OPS, PM = 'ops', 'pmx'


class Carried(rules.RulesHelpers, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.project / external_lanes.FILE).write_text(json.dumps(LANES), encoding='utf-8')
        self.addCleanup(lambda: (self.project / external_lanes.FILE).unlink(missing_ok=True))

    def deployment(self, operators=None, **settings):
        document = json.loads((self.root / 'deployment.private.json').read_text(encoding='utf-8'))
        document.pop('external_builder_contributions', None)
        document.pop('http_state', None)                                  # r2: a test may name its own state path
        (self.root / 'deployment.private.json').write_text(json.dumps(document), encoding='utf-8')
        super().deployment(operators=[OPS, PM] if operators is None else operators, **settings)

    def carry(self, task, lane='zcbuild', actor=OPS):
        return self.post_review(task, actor, {
            'schema_version': 1, 'operation': 'contribute', 'operation_id': 'c-' + secrets.token_hex(8),
            'task': task, 'previous': None, 'repository': 'ssh://git/example', 'commit': rules.COMMIT,
            'base_commit': rules.BASE, 'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'f' * 64},
            'summary': 'Carried for an external lane', 'supersedes': None, 'carried_for': {'lane': lane}})

    def approve_with(self, task, actor, contribution, lane):
        return self.post_review(task, actor, {
            'schema_version': 1, 'operation': 'approve', 'operation_id': 'a-' + secrets.token_hex(8),
            'task': task, 'previous': contribution, 'contribution': contribution,
            'summary': 'Reviewed and approved', 'reviewer_lane': {'lane': lane}})

    def issue(self, task):
        return next(row for row in self.rows() if row.get('id') == task)

    def test_a_carried_round_trip_and_the_same_vendor_refusal(self):
        self.deployment(external_builder_contributions=True, independent_approval=True)
        task = self.task('carried ' + secrets.token_hex(4), assignee=OPS)
        made = self.carry(task)
        self.assertEqual(0, made['returncode'], made['stderr'])
        contribution = json.loads(made['stdout'])['comment_id']
        stored = [json.loads(c['text'][len(rw.PREFIX):]) for c in self.issue(task)['comments']
                  if c['text'].startswith(rw.PREFIX)]
        self.assertEqual({'lane': 'zcbuild', 'vendor': 'zai', 'model_family': 'glm'}, stored[-1]['carried_for'])
        before = self.rows()
        with self.assertRaisesRegex(ValueError, 'glmrev.*zcbuild.*zai'):       # the endpoint refuses by raising
            self.approve_with(task, PM, contribution, 'glmrev')
        self.assertEqual(before, self.rows())
        other = self.approve_with(task, PM, contribution, 'agyim')
        self.assertEqual(0, other['returncode'], other['stderr'])
        self.assertEqual((True, None), rw.independent_approval_state(self.issue(task)))

    def test_off_by_default(self):
        self.deployment(independent_approval=True)
        task = self.task('carried off ' + secrets.token_hex(4), assignee=OPS)
        before = self.rows()
        with self.assertRaisesRegex(ValueError, 'external_builder_contributions'):
            self.carry(task)
        self.assertEqual(before, self.rows())

    def web(self, agent=True):
        root = self.root

        class HttpHarness(fixes.Harness):
            def make_backend(harness_self):
                import http_service
                return http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(root),
                                                    service=harness_self.service)
        harness = HttpHarness(methodName='runTest')
        harness.setUp()
        self.addCleanup(harness._stop_server)
        admin = harness.admin_token()
        olga = harness.create_account(admin, 'olga', 'olga-password-1')
        made = harness.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'Carried web'}, token=admin)
        self.assertEqual(201, made.status, made.data)
        member = harness.request('PUT', '/v1/projects/pp/members/' + olga, {'role': 'owner'}, token=admin)
        self.assertEqual(200, member.status, member.data)
        token = harness.login('olga', 'olga-password-1')[0]
        if agent:
            made = harness.request('POST', '/v1/agents', {'name': 'zcbuild', 'projects': ['pp']}, token=token)
            self.assertEqual(201, made.status, made.data)
        return harness, token

    def test_a_lane_that_is_an_agent_is_refused_on_the_cli_route(self):
        self.deployment(external_builder_contributions=True, independent_approval=True)
        harness, _ = self.web()
        state = self.root / 'http-state.json'
        self.assertFalse(state.exists())
        shutil.copyfile(str(harness.tmp / 'state.json'), str(state))     # what the forced command reads
        self.addCleanup(lambda: state.unlink(missing_ok=True))
        task = self.task('carried agent ' + secrets.token_hex(4), assignee=OPS)
        before = self.rows()
        with self.assertRaisesRegex(ValueError, 'lane zcbuild is a known actor'):
            self.carry(task)
        self.assertEqual(before, self.rows())

    def cli_state(self, harness):
        state = self.root / 'http-state.json'
        self.assertFalse(os.path.lexists(str(state)))
        shutil.copyfile(str(harness.tmp / 'state.json'), str(state))     # what the forced command reads
        self.addCleanup(lambda: state.unlink(missing_ok=True))

    def refused_on_the_cli_route(self, pattern):
        task = self.task('carried cli ' + secrets.token_hex(4), assignee=OPS)
        before = self.rows()
        with self.assertRaisesRegex(ValueError, pattern):
            self.carry(task)
        self.assertEqual(before, self.rows())

    def test_an_account_whose_user_name_is_the_lane_is_refused_on_the_cli_route(self):
        # r2 (Neon 2): an account with user name 'zcbuild' AND a display name, not a member of the project, was not a
        # known name on the CLI route (assignee_identities gives one name per account, and members only).
        self.deployment(external_builder_contributions=True, independent_approval=True)
        harness, _ = self.web(agent=False)
        admin = harness.admin_token()
        made = harness.request('POST', '/v1/accounts', {'username': 'zcbuild', 'display_name': 'Zed Builder'}, token=admin)
        self.assertEqual(201, made.status, made.data)
        self.cli_state(harness)
        self.refused_on_the_cli_route('lane zcbuild is a known actor')

    def test_a_disabled_agent_named_as_the_lane_is_refused_on_the_cli_route(self):
        self.deployment(external_builder_contributions=True, independent_approval=True)
        harness, token = self.web()
        agents = harness.request('GET', '/v1/agents', token=token).data['items']
        agent = next(a['id'] for a in agents if a['name'] == 'zcbuild')
        done = harness.request('POST', '/v1/agents/%s/disable' % agent, {}, token=token)
        self.assertIn(done.status, (200, 204), done.data)
        self.cli_state(harness)
        self.refused_on_the_cli_route('lane zcbuild is a known actor')

    def test_a_dangling_authority_link_fails_closed_on_the_cli_route(self):
        self.deployment(external_builder_contributions=True, independent_approval=True)
        state = self.root / 'http-state.json'
        self.assertFalse(os.path.lexists(str(state)))
        os.symlink(str(self.root / 'no-such-state.json'), str(state))
        self.addCleanup(lambda: state.unlink(missing_ok=True))
        self.refused_on_the_cli_route('accounts and agents could not be read')

    def test_the_deployments_state_path_is_read_on_the_cli_route(self):
        # r2 (combined RC, cli-known-actors d): a deployment that names its http_state elsewhere was not read.
        harness, _ = self.web()
        elsewhere = self.root / 'state-elsewhere' / 'http-state.json'
        elsewhere.parent.mkdir(exist_ok=True)
        shutil.copyfile(str(harness.tmp / 'state.json'), str(elsewhere))
        self.addCleanup(lambda: elsewhere.unlink(missing_ok=True))
        self.deployment(external_builder_contributions=True, independent_approval=True, http_state=str(elsewhere))
        self.assertFalse(os.path.lexists(str(self.root / 'http-state.json')))
        self.refused_on_the_cli_route('lane zcbuild is a known actor')

    def test_an_unreadable_state_file_fails_closed_on_the_cli_route(self):
        # r2 (pins, M15): a state file that is there but cannot be read refuses.
        self.deployment(external_builder_contributions=True, independent_approval=True)
        state = self.root / 'http-state.json'
        self.assertFalse(os.path.lexists(str(state)))
        state.write_text('{not json', encoding='utf-8')
        self.addCleanup(lambda: state.unlink(missing_ok=True))
        self.refused_on_the_cli_route('accounts and agents could not be read')

    def test_a_lane_that_is_an_agent_is_refused_on_the_web_route(self):
        self.deployment(external_builder_contributions=True, independent_approval=True)
        harness, token = self.web()
        task = self.task('carried web ' + secrets.token_hex(4), assignee=OPS)
        before = self.rows()
        body = {'operation': 'contribute', 'schema_version': 1, 'operation_id': 'w-' + secrets.token_hex(8),
                'previous': None, 'repository': 'ssh://git/example', 'commit': rules.COMMIT, 'base_commit': rules.BASE,
                'supersedes': None, 'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'f' * 64},
                'summary': 'Carried over the web', 'carried_for': {'lane': 'zcbuild'}}
        response = harness.request('POST', '/v1/projects/pp/tasks/%s/reviews' % task, body, token=token)
        self.assertEqual(409, response.status, response.data)
        self.assertIn('account or an agent', response.data['error']['message'])
        self.assertEqual(before, self.rows())


class TheServiceStore(fixes.Harness):
    def test_the_services_own_store_does_not_record_a_carried_contribution(self):
        admin = self.admin_token()
        alex = self.create_account(admin, 'alex', 'alex-password-1')
        token = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(token, 'Alpha')
        task = self.create_task(token, project, 'delivery').data
        body = dict(fixes.CONTRIBUTION, operation='contribute', schema_version=1, operation_id='op-1', previous=None,
                    carried_for={'lane': 'codexg'})
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task['id']), body, token=token)
        self.assertEqual(422, response.status, response.data)
        self.assertIn('tracker backend', response.data['error']['message'])
        self.assertTrue(alex)


for name in unittest.defaultTestLoader.getTestCaseNames(rules.RulesHelpers):
    if name not in Carried.__dict__:
        setattr(Carried, name, None)
for name in unittest.defaultTestLoader.getTestCaseNames(fixes.Harness):
    if name not in TheServiceStore.__dict__:
        setattr(TheServiceStore, name, None)


if __name__ == '__main__':
    unittest.main()
