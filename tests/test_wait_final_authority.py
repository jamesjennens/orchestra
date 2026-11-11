"""An authority change after projection must match a fresh wait, never its old data."""
import json
import unittest
from unittest import mock

import http_service
import test_coordinator_grant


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
        if form == 'busy':
            route += '&timeout=20&since=' + baseline.data['fingerprint']
        original = http_service.ApiHandler._notes_waking
        armed = [True]

        def after_projection(handler, principal):
            notes = original(handler, principal)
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
            return notes

        with mock.patch.object(http_service.ApiHandler, '_notes_waking', after_projection), \
                mock.patch.object(http_service.ApiHandler._wait_slots, 'take', return_value=False):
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
