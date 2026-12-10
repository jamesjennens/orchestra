"""jjbp-j02.678 PLAN-678-r7 7.1 (r7 MUST 3): the writer comments on the ops task ONLY, without project-wide
CAP_TASKS, and only while its grant is active. Disposable backend, real HTTP route.

Round 3: a grant's author is the stored 7yem tuple of the verified admin who wrote it. The deployment hooks
(installation admin author tuples, ops task per project) are set through the service's two hooks, except in the
two tests that use the real author rule. Every fail-closed site below has an error-injection test.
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
from http_auth import HttpError  # noqa: E402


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
        self.admin_tuple = ('session', self.admin_actor, None)
        # The deployment hooks: the installation admin author tuples, and the ops task per project.
        self.patches = [mock.patch.object(ApiHandler, '_ops_grant_admin_actors',
                                          lambda handler, project_id: frozenset({self.admin_tuple})),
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
                                              actor='admin', author=self.admin_tuple,
                                              written_at='2026-12-10T06:00:00+00:00')
        self.place(task, body, 'admin')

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

    def test_a_grant_comment_by_a_non_admin_label_does_not_count(self):
        body = GRANT_PREFIX + canonical_grant('grant', self.writer_tuple(), reason='x', actor='x',
                                              author=self.admin_tuple, written_at='2026-12-10T06:00:00+00:00')
        self.place(self.ops_task, body, 'someone-else')
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_a_grant_authored_by_a_credential_of_the_admin_user_does_not_count(self):
        # The issuer's user id is not a session: a credential author never counts (addendum item 1).
        body = GRANT_PREFIX + canonical_grant('grant', self.writer_tuple(), reason='x', actor='admin',
                                              author=('credential', self.admin_actor, 'agent_' + 'c' * 16),
                                              written_at='2026-12-10T06:00:00+00:00')
        self.place(self.ops_task, body, 'admin')
        self._real_author_rule()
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

    def test_a_different_agents_credential_is_refused_even_under_the_grant_for_this_agent(self):
        # Addendum item 4: every agent credential has project_id None, so the match must be the positive tuple.
        other_id, _, _ = self.agent_secret(self.alex, projects=[self.project], name='other-writer')
        issued = self.request('POST', '/v1/agents/%s/credentials' % other_id, {'scopes': ['read']}, token=self.alex)
        self.assertEqual(201, issued.status, issued.data)
        self.grant(self.ops_task)
        self.assertEqual(403, self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.ops_task),
                                           {'text': 'other agent'}, token=issued.data['credential']['secret'],
                                           key='other-agent-1').status)

    def test_a_credential_bound_to_another_project_is_not_admitted(self):
        # Round 4: the route's project gate refuses this first, so the check is driven directly (defence in depth).
        from types import SimpleNamespace
        self.grant(self.ops_task)
        handler = ApiHandler.__new__(ApiHandler)
        handler.backend = self.backend
        handler.service = self.service
        principal = SimpleNamespace(via='credential', user_id=self.alex_user, agent_id=self.writer_id,
                                    credential_project=None)
        ctx = SimpleNamespace(principal=principal)
        self.assertTrue(handler._ops_writer_admitted(ctx, self.project, self.ops_task))
        principal.credential_project = 'prj_' + 'f' * 16
        self.assertFalse(handler._ops_writer_admitted(ctx, self.project, self.ops_task))

    # Fail-closed sites with error-injection (round 3 R2.4 gaps): each returns 403 and never admits.
    def test_an_unreadable_task_row_admits_nothing(self):
        self.grant(self.ops_task)
        with mock.patch.object(self.backend.__class__, 'get_task', side_effect=HttpError(500, 'unreadable', 'unreadable')):
            self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_an_unreadable_author_state_admits_nothing(self):
        # Real injection: the people read raises inside _ops_grant_admin_actors, which then counts nobody.
        self._real_author_rule()
        self.grant(self.ops_task)
        with mock.patch.object(self.service, 'standing_people', side_effect=RuntimeError('unreadable')):
            self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_an_unreadable_link_read_admits_nothing(self):
        # Real injection: the area's link cannot be read, so the link is INDETERMINATE and the owner's grant does
        # not count. (Without the injection this owner is also refused, because the area store is not wired on
        # main; the standalone rule itself is proven in tests/test_j02678_pm_standing.py.)
        self._real_author_rule()
        body = GRANT_PREFIX + canonical_grant('grant', self.writer_tuple(), reason='test', actor='alex',
                                              author=('session', self.alex_user, None),
                                              written_at='2026-12-10T06:00:00+00:00')
        self.place(self.ops_task, body, 'alex')
        with mock.patch.object(self.backend, 'reference_links', side_effect=HttpError(500, 'unreadable', 'x')):
            self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    def test_an_unreadable_grant_check_admits_nothing(self):
        # Fail-closed site: lanefile.grants.grant_active raising ValueError keeps CAP_TASKS.
        self.grant(self.ops_task)
        with mock.patch('lanefile.grants.grant_active', side_effect=ValueError('unreadable')):
            self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)

    # The real author rule (Q-R2-1 = kittrial-yncq Q1): the setUp hook is removed for these tests only.
    def _real_author_rule(self):
        self.patches[0].stop()
        self.patches[0] = mock.patch.object(ApiHandler, '_ops_grant_admin_actors', ApiHandler._ops_grant_admin_actors)
        self.patches[0].start()
        self.addCleanup(self.patches[0].stop)

    def test_a_grant_authored_by_a_superuser_session_counts_under_the_real_rule(self):
        self._real_author_rule()
        self.grant(self.ops_task)
        self.assertEqual(201, self.post(self.writer_secret, self.ops_task).status)

    def test_a_grant_authored_by_an_account_with_no_standing_does_not_count(self):
        self._real_author_rule()
        body = GRANT_PREFIX + canonical_grant('grant', self.writer_tuple(), reason='test', actor='x',
                                              author=('session', 'usr_' + 'a' * 16, None),
                                              written_at='2026-12-10T06:00:00+00:00')
        self.place(self.ops_task, body, 'x')
        self.assertEqual(403, self.post(self.writer_secret, self.ops_task).status)


if __name__ == '__main__':
    import unittest
    unittest.main()
