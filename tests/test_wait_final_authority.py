"""An authority change after projection must match a fresh wait, never its old data."""
import json
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import http_auth
import http_authority
import http_service
import test_coordinator_grant


class WaitAuthorityPhaseTests(unittest.TestCase):
    def setUp(self):
        self.monotone = 100
        self.raw = 80
        self.agent = {'id': 'agent', 'enabled': True, 'role': 'worker',
                      'projects': ['second', 'missing', 'first', 'first']}
        self.credential = {'agent_id': 'agent', 'user_id': 'worker', 'revoked': False,
                           'project_id': None, 'actor': 'agent', 'scopes': ['tasks'],
                           'expires_at': 120, 'agent_raw_expires_at': 90}
        self.state = {'agents': {'agent': self.agent}, 'credentials': {'key': self.credential},
                      'users': {'worker': {'id': 'worker', 'disabled': False},
                                'owner': {'id': 'owner', 'disabled': False}},
                      'projects': {'first': {}, 'second': {}},
                      'memberships': {'first': {'worker': 'coordinator', 'owner': 'owner'},
                                      'second': {'worker': 'viewer'}},
                      'coordinator_grants': {'first': {'agent': {'granted_by': 'owner'}}}}
        self.service = http_auth.Service(SimpleNamespace(
            state=self.state, lock=threading.RLock(), now=lambda: self.raw,
            # The store's own authority refresh (on main since .592's base, d44f0757): this in-memory state has no
            # file behind it, so there is nothing newer to adopt.
            refresh_authority=lambda **_kwargs: None,
            records=SimpleNamespace(monotonic_now=lambda: self.monotone)))
        self.principal = http_auth.Principal('worker', 'Worker', False, 'credential', 'agent',
                                             credential_id='key', agent_id='agent')

    def previous_phase(self):
        """Compute the old scope via the ordinary live predicates."""
        self.service.revalidate_authority(self.principal)
        identity = {'id': self.agent['id'], 'actor': self.service.agent_actor(self.agent),
                    'projects': list(self.agent['projects']), 'role': self.agent['role']}
        projects = []
        for project in sorted(set(identity['projects'])):
            rights = []
            for capability in (http_authority.CAP_READ, http_authority.CAP_COORDINATE):
                try:
                    _project, role = self.service.check_authority(self.principal, project, capability)
                except http_auth.HttpError as error:
                    if error.status not in (403, 404):
                        raise
                else:
                    rights.append((capability, role))
            projects.append((project, tuple(rights)))
        # kittrial-5bb.207 C3 (v5 MUST-2): the scope also names the note set N, the coordinate capability AND the
        # account's own owner or coordinator role, the first 50 sorted.
        notes = tuple(project for project, rights in projects
                      if any(capability == http_authority.CAP_COORDINATE for capability, _role in rights)
                      and self.state['memberships'].get(project, {}).get(self.principal.user_id)
                      in ('owner', 'coordinator'))[:50]
        return identity, (identity['id'], identity['actor'], tuple(projects),
                          tuple(self.principal.scopes), self.principal.credential_project, notes)

    def test_exact_identity_scope_and_denials_across_projects(self):
        actual = self.service.agent_wait_authority(self.principal)
        self.assertEqual(self.previous_phase(), actual)
        read = (http_authority.CAP_READ, 'credential')
        coordinate = (http_authority.CAP_COORDINATE, 'credential')
        self.assertEqual((('first', (read, coordinate)), ('missing', ()), ('second', (read,))),
                         actual[1][2])

    def test_grant_removal_and_role_changes_apply_on_next_phase(self):
        read = (http_authority.CAP_READ, 'credential')
        grant = self.state['coordinator_grants']['first'].pop('agent')
        self.assertEqual((read,), self.service.agent_wait_authority(self.principal)[1][2][0][1])
        self.state['coordinator_grants']['first']['agent'] = grant
        self.state['memberships']['first']['owner'] = 'coordinator'
        self.assertEqual((read,), self.service.agent_wait_authority(self.principal)[1][2][0][1])
        self.state['memberships']['first']['owner'] = 'owner'
        self.state['memberships']['first']['worker'] = 'contributor'
        self.assertEqual((read,), self.service.agent_wait_authority(self.principal)[1][2][0][1])
        del self.state['memberships']['first']['worker']
        actual = self.service.agent_wait_authority(self.principal)
        self.assertEqual((), actual[1][2][0][1])
        self.assertEqual(self.previous_phase(), actual)

    def test_scope_and_identity_come_from_current_state(self):
        identity, _scope = self.service.agent_wait_authority(self.principal)
        replacement = dict(self.agent, id='replacement', role='coordinator', projects=['second'])
        self.state['agents']['replacement'] = replacement
        self.credential.update(agent_id='replacement', actor='replacement',
                               scopes=['checkpoints'], project_id='second')
        self.agent = replacement
        actual = self.service.agent_wait_authority(self.principal)
        self.assertEqual(self.previous_phase(), actual)
        self.assertEqual(('replacement', 'replacement'), actual[1][:2])
        self.assertEqual((('checkpoints',), 'second', ()), actual[1][3:])     # kittrial-5bb.207 C3: N is last
        self.assertEqual('agent', identity['actor'])
        self.assertEqual('replacement', self.principal.actor)

    def test_disabled_agent_and_revoked_credential_fail_before_any_decision(self):
        for record, field, value in ((self.agent, 'enabled', False),
                                     (self.credential, 'revoked', True)):
            with self.subTest(field=field), mock.patch('http_auth.decide', wraps=http_auth.decide) as decide:
                old = record[field]
                record[field] = value
                with self.assertRaises(http_auth.HttpError) as refused:
                    self.service.agent_wait_authority(self.principal)
                self.assertEqual(401, refused.exception.status)
                decide.assert_not_called()
                record[field] = old

    def test_each_decision_reads_its_own_clock_between_entry_and_exit(self):
        with mock.patch.object(self.service, '_expiry_now', side_effect=range(100, 108)) as clock, \
                mock.patch('http_auth.decide', wraps=http_auth.decide) as decide:
            self.service.agent_wait_authority(self.principal)
        self.assertEqual(8, clock.call_count)
        self.assertEqual(list(range(101, 107)), [call.args[1]['now'] for call in decide.call_args_list])

    def test_expiry_after_decisions_is_refused_on_either_clock(self):
        real_decide = http_auth.decide
        for clock, deadline, before in (('monotone', 120, 100), ('raw', 90, 80)):
            calls = []

            def decide(*args, **kwargs):
                calls.append(args[1]['capability'])
                try:
                    return real_decide(*args, **kwargs)
                finally:
                    if len(calls) == 6:
                        setattr(self, clock, deadline)

            with self.subTest(clock=clock), mock.patch('http_auth.decide', side_effect=decide):
                with self.assertRaises(http_auth.HttpError) as refused:
                    self.service.agent_wait_authority(self.principal)
                self.assertEqual(401, refused.exception.status)
                self.assertEqual(http_auth.CREDENTIAL_EXPIRED_MESSAGE, refused.exception.message)
                self.assertEqual(6, len(calls))
            setattr(self, clock, before)


class FinalExitTests(test_coordinator_grant.Grants):
    def setUp(self):
        super().setUp()
        self.assertEqual(200, self.grant().status)
        made = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                            {'title': 'Final authority boundary'}, token=self.tokens['olive'])
        self.assertEqual(201, made.status, made.data)
        self.task = made.data['id']
        self.assertEqual(200, self.request('POST', self.base(self.task) + '/claim', {},
                                           token=self.agent).status)
        self.assertEqual(201, self.request('POST', self.base(self.task) + '/comments',
                                           {'text': 'Owner asks for action'},
                                           token=self.tokens['olive']).status)

    @staticmethod
    def stable(body):
        return {key: value for key, value in body.items()
                if key not in ('request_id', 'generated_at')}

    def exercise(self, form, loss):
        route = '/v1/agents/me/wait'
        if form != 'worker':
            route += '?form=coordinator&comments=others'
        baseline = self.request('GET', route, token=self.agent)
        self.assertEqual(200, baseline.status, baseline.data)
        self.assertIn(self.task, json.dumps(baseline.data))
        if form in ('busy', 'timeout'):
            route += '&timeout=20&since=' + baseline.data['fingerprint']
        original = http_service.ApiHandler._notes_waking
        original_final = http_service.ApiHandler._finalize_wait
        armed = [True]

        def change_authority():
            if armed[0]:
                armed[0] = False
                if loss == 'credential':
                    credential = next(key for key, value in self.service.state['credentials'].items()
                                      if value.get('agent_id') == self.agent_id)
                    changed = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' %
                                           (self.agent_id, credential), {}, token=self.tokens['cora'])
                elif loss == 'membership':
                    changed = self.request('DELETE', '/v1/projects/%s/members/%s' %
                                           (self.project, self.ids['cora']), token=self.tokens['olive'])
                elif form == 'worker':
                    changed = self.request('PATCH', '/v1/agents/%s' % self.agent_id,
                                           {'projects': []}, token=self.tokens['cora'])
                else:
                    changed = self.grant(method='DELETE')
                self.assertIn(changed.status, (200, 204), changed.data)

        def after_projection(handler, principal, **kwargs):
            notes = original(handler, principal, **kwargs)         # kittrial-5bb.207 C3: the note set N is passed
            if form not in ('busy', 'timeout'):
                change_authority()
            return notes

        def before_final(handler, ctx, status, body):
            if form == 'timeout' and armed[0]:
                self.assertIs(True, body['wait']['timed_out'])
            if form in ('busy', 'timeout'):
                change_authority()
            return original_final(handler, ctx, status, body)

        with mock.patch.object(http_service.ApiHandler, '_notes_waking', after_projection), \
                mock.patch.object(http_service.ApiHandler, '_wait_pause', return_value=0), \
                mock.patch.object(http_service.ApiHandler, 'WAIT_GLOBAL_CAP',
                                  0 if form == 'busy' else 20), \
                mock.patch.object(http_service.ApiHandler, '_finalize_wait', before_final):
            answer = self.request('GET', route, token=self.agent)
            fresh = self.request('GET', route, token=self.agent)
        self.assertFalse(armed[0])
        self.assertEqual(fresh.status, answer.status, answer.data)
        self.assertEqual(self.stable(fresh.data), self.stable(answer.data))
        self.assertNotIn(self.task, json.dumps(answer.data))

    def test_worker_immediate_credential_revoke(self):
        self.exercise('worker', 'credential')

    def test_worker_immediate_member_delete(self):
        self.exercise('worker', 'membership')

    def test_worker_immediate_project_grant_end(self):
        self.exercise('worker', 'grant')

    def test_coordinator_immediate_credential_revoke(self):
        self.exercise('coordinator', 'credential')

    def test_coordinator_immediate_member_delete(self):
        self.exercise('coordinator', 'membership')

    def test_coordinator_immediate_grant_end(self):
        self.exercise('coordinator', 'grant')

    def test_coordinator_busy_credential_revoke(self):
        self.exercise('busy', 'credential')

    def test_coordinator_busy_member_delete(self):
        self.exercise('busy', 'membership')

    def test_coordinator_busy_grant_end(self):
        self.exercise('busy', 'grant')

    def test_coordinator_timeout_grant_end(self):
        self.exercise('timeout', 'grant')

    def test_busy_reply_has_no_projection_and_keeps_the_fingerprint_and_retry_header(self):
        route = '/v1/agents/me/wait?form=coordinator&comments=others'
        baseline = self.request('GET', route, token=self.agent)
        self.assertEqual(200, baseline.status, baseline.data)
        since = baseline.data['fingerprint']
        with mock.patch.object(http_service.ApiHandler._wait_slots, 'take', return_value=False), \
                mock.patch.object(http_service.ApiHandler, '_coordinator_pass') as project:
            answer = self.request('GET', route + '&timeout=20&since=' + since, token=self.agent)
        project.assert_not_called()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual('5', answer.headers.get('retry-after'))
        self.assertEqual({'schema': baseline.data['schema'], 'form': 'coordinator',
                          'agent': self.agent_id, 'fingerprint': since, 'changed': False,
                          'wait': {'blocked': False, 'reason': 'busy'},
                          'credential_expiry': baseline.data['credential_expiry']}, self.stable(answer.data))

    def unchanged(self, coordinator):
        """The final check changes neither status nor serialized authorized body."""
        original = http_service.ApiHandler._finalize_wait
        captured = []

        def check(handler, ctx, status, body):
            before = json.dumps(body, ensure_ascii=False)
            result = original(handler, ctx, status, body)
            self.assertEqual(status, result[0])
            self.assertEqual(before, json.dumps(result[1], ensure_ascii=False))
            captured.append(True)
            return result

        route = '/v1/agents/me/wait' + ('?form=coordinator&comments=others' if coordinator else '')
        with mock.patch.object(http_service.ApiHandler, '_finalize_wait', check):
            answer = self.request('GET', route, token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([True], captured)

    def test_authorized_worker_body_is_byte_identical(self):
        self.unchanged(False)

    def test_authorized_coordinator_body_is_byte_identical(self):
        self.unchanged(True)
