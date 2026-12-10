"""jjbp-j02.678 PLAN-678-r7 7.1 (r7 MUST 3): the writer comments on the ops task ONLY, without project-wide
CAP_TASKS, and only while its grant is active. Disposable backend, real HTTP route.

The grant comments are placed in the backend state the way the admin operation will write them (the admin
operation itself is a stub until QUESTIONS-678-build-r2 Q-R2-1). The installation admin author list and the
ops task id are deployment configuration; the tests set them through the service's two hooks.
"""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_http_agents import AgentHarness  # noqa: E402
from lanefile.grants import PREFIX as GRANT_PREFIX, canonical_grant  # noqa: E402
from http_service import ApiHandler  # noqa: E402


class OpsWriterRoute(AgentHarness):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.create_account(self.admin, 'alex', 'alex-password-1')
        self.alex = self.login('alex', 'alex-password-1')[0]
        self.alex_user = next(u for u in self.service.state['users'].values() if u['username'] == 'alex')['id']
        self.project = self.create_project(self.alex, 'Ops')
        self.writer_id, _, _ = self.agent_secret(self.alex, projects=[self.project], name='lane-file-watch')
        # The writer holds no project-wide task rights: a read-scoped credential (7.1, r7 MUST 3).
        issued = self.request('POST', '/v1/agents/%s/credentials' % self.writer_id, {'scopes': ['read']},
                              token=self.alex)
        self.assertEqual(201, issued.status, issued.data)
        self.writer_secret = issued.data['credential']['secret']
        self.ops_task = self.create_task(self.alex, self.project, 'ops notices').data['id']
        self.other_task = self.create_task(self.alex, self.project, 'other work').data['id']
        self.admin_actor = self.admin_user['id']
        # The deployment hooks: the installation admin author list, and the ops task per project.
        self.patches = [mock.patch.object(ApiHandler, '_ops_grant_admin_actors',
                                          lambda handler, project_id: frozenset({self.admin_actor})),
                        mock.patch.object(ApiHandler, '_ops_task_for',
                                          lambda handler, project_id: self.ops_task)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def writer_tuple(self):
        return {"via": "credential", "user_id": self.alex_user, "agent_id": self.writer_id}

    def place(self, task, body, author):
        comments = self.backend.state['tasks'][task].setdefault('comments', [])
        comments.append({'id': 'cmt-%d' % (len(comments) + 1), 'text': body, 'author': author,
                         'created_at': '2026-12-10T06:00:00+00:00'})

    def grant(self, task, action='grant', principal=None):
        body = GRANT_PREFIX + canonical_grant(action, principal or self.writer_tuple(), reason='test',
                                              actor='admin', written_at='2026-12-10T06:00:00+00:00')
        self.place(task, body, self.admin_actor)

    def post(self, token, task, text='hello from the writer'):
        self.keys = getattr(self, 'keys', 0) + 1
        return self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, task),
                            {'text': text}, token=token, key='ops-writer-key-%04d' % self.keys)

    def test_without_a_grant_the_writer_is_refused_on_the_ops_task(self):
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_with_an_active_grant_the_writer_comments_on_the_ops_task(self):
        self.grant(self.ops_task)
        result = self.post(self.writer_secret, self.ops_task)
        self.assertEqual(201, result.status, result.data)
        self.assertEqual('hello from the writer', result.data['comment']['text'])

    def test_the_grant_never_admits_the_writer_to_another_task(self):
        self.grant(self.ops_task)
        self.assertEqual(403, self.post(self.writer_secret, self.other_task).status)

    def test_a_revoke_after_the_grant_refuses_again(self):
        self.grant(self.ops_task)
        self.grant(self.ops_task, action='revoke')
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_a_grant_by_a_non_admin_author_does_not_count(self):
        body = GRANT_PREFIX + canonical_grant('grant', self.writer_tuple(), reason='x', actor='x',
                                              written_at='2026-12-10T06:00:00+00:00')
        self.place(self.ops_task, body, 'someone-else')
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_a_session_of_the_same_user_does_not_inherit_the_writers_grant(self):
        # alex created the project, so as an owner the session holds CAP_TASKS anyway. Demote alex to viewer
        # (test-only state edit) so the session has no task rights; the grant on the credential's tuple must not help.
        self.service.state['memberships'][self.project][self.alex_user] = 'viewer'
        self.grant(self.ops_task)
        self.assertEqual(403, self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.ops_task),
                                           {'text': 'as a session'}, token=self.alex, key='session-1').status)

    def test_the_writer_still_has_no_project_wide_task_rights(self):
        self.grant(self.ops_task)
        self.assertEqual(403, self.request('POST', '/v1/projects/%s/tasks' % self.project, {'title': 'x'},
                                           token=self.writer_secret, key='writer-create').status)

    def test_an_ops_task_that_is_not_configured_admits_nothing(self):
        self.grant(self.other_task)
        with mock.patch.object(ApiHandler, '_ops_task_for', lambda handler, project_id: None):
            self.assertEqual(403, self.post(self.writer_secret, self.other_task).status)

    # The real author rule (Q-R2-1 = kittrial-yncq Q1): the setUp hook is removed for these two tests only.
    def _real_author_rule(self):
        self.patches[0].stop()
        self.patches[0] = mock.patch.object(ApiHandler, '_ops_grant_admin_actors', ApiHandler._ops_grant_admin_actors)
        self.patches[0].start()
        self.addCleanup(self.patches[0].stop)

    def test_a_grant_authored_by_a_superuser_counts_under_the_real_rule(self):
        self._real_author_rule()
        self.grant(self.ops_task)
        self.assertEqual(201, self.post(self.writer_secret, self.ops_task).status)

    def test_a_grant_authored_by_an_account_with_no_standing_does_not_count(self):
        self._real_author_rule()
        body = GRANT_PREFIX + canonical_grant('grant', self.writer_tuple(), reason='test', actor='x',
                                              written_at='2026-12-10T06:00:00+00:00')
        self.place(self.ops_task, body, 'usr_' + 'a' * 16)
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)
