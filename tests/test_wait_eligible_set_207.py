"""kittrial-5bb.207 addendum 2 (VERIFIED with conditions), step C3: ONE eligible set through every reader (MUST-2).

v4 MUST-2 and v5 MUST-2, with the PM's archive ruling (fail closed) and the delivery conditions T2b-notes, T2b-empty and Q1.
The decision phase computes, live per pass:
- E, each project's rights, where an ARCHIVED project contributes none;
- N, the note destinations: coordinate capability AND the account's own owner or coordinator role, the first 50 sorted.
Both are part of the scope, so of the binding. The worker rows, the coordinator projects and the notes reader use E and
N, never a fresh list of their own. Real HTTP.
"""
import json
import unittest
from pathlib import Path
from unittest import mock

import http_auth
import http_service
import test_coordinator_grant


class EligibleSetCase(test_coordinator_grant.Grants):
    def new_project(self, name):
        made = self.request('POST', '/v1/projects', {'name': name}, token=self.tokens['olive'])
        self.assertIn(made.status, (200, 201), made.data)
        return made.data.get('id') or made.data.get('project', {}).get('id')

    def assign(self, projects, agent_id=None, token=None):
        moved = self.request('PATCH', '/v1/agents/%s' % (agent_id or self.agent_id), {'projects': projects},
                             token=token or self.tokens['cora'])
        self.assertEqual(200, moved.status, moved.data)

    def archive(self, project):
        answer = self.request('POST', '/v1/projects/%s/archive' % project, {}, token=self.tokens['olive'])
        self.assertIn(answer.status, (200, 204), answer.data)

    def scope(self, secret=None):
        return self.service.agent_wait_authority(self.service.authenticate(secret or self.agent))[1]

    def last_used(self, credential_id):
        stored = json.loads(Path(self.service.store.path).read_text(encoding='utf-8'))
        return stored['credentials'][credential_id].get('last_used')


class ArchiveTests(EligibleSetCase):
    def setUp(self):
        super().setUp()
        self.q = self.new_project('Queue')
        self.assertEqual(200, self.member('cora', 'coordinator', project=self.q).status)
        self.assign([self.project, self.q])

    def read_projects_of_a_worker_wait(self):
        read = []
        real = http_service.ApiHandler._agent_project_tasks

        def recording(handler, project_id, many=False):
            read.append(project_id)
            return real(handler, project_id, many)
        with mock.patch.object(http_service.ApiHandler, '_agent_project_tasks', recording):
            answer = self.request('GET', '/v1/agents/me/wait', token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        return read, answer

    def test_an_archived_project_contributes_no_rights_and_is_never_read(self):
        self.archive(self.q)
        rights = dict(self.scope()[2])
        self.assertEqual((), rights[self.q])
        self.assertTrue(rights[self.project])
        read, _answer = self.read_projects_of_a_worker_wait()
        self.assertNotIn(self.q, read)
        self.assertIn(self.project, read)

    def test_an_archived_project_is_never_a_coordinator_wait_project(self):
        self.assertEqual(200, self.grant().status)
        self.assertEqual(200, self.grant(project=self.q).status)
        self.archive(self.q)
        answer = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.project], answer.data['projects'])

    def test_archiving_after_the_reply_drops_the_stamp(self):
        principal = self.service.authenticate(self.agent, private_activity=True)
        binding = self.service.wait_binding(self.service.agent_wait_authority(principal)[1], 'worker')
        credential_id = principal.credential_id
        with self.service.store.lock:
            credential = self.service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()
        before = self.last_used(credential_id)
        self.assertTrue(self.service.accept_wait_activity(principal, binding))
        self.archive(self.q)                                         # after the reply, before the fold
        with self.service.store.lock:
            self.service._flush_activity(wait=0.0)
        self.assertEqual(before, self.last_used(credential_id))
        self.assertEqual([], self.service._accepted_activity.get(('credential', credential_id), []))

    def test_archived_only_answers_exactly_as_no_project_and_stamps_nothing(self):
        frozen = 1800000000.0
        with mock.patch.object(self.service, '_now', lambda: frozen):
            self.assign([self.q])
            self.archive(self.q)
            archived_only = self.request('GET', '/v1/agents/me/wait', token=self.agent)
            self.assign([])
            no_project = self.request('GET', '/v1/agents/me/wait', token=self.agent)
        self.assertEqual(200, archived_only.status, archived_only.data)
        self.assertEqual((no_project.status, no_project.data), (archived_only.status, archived_only.data))
        self.assertNotIn('claiming', archived_only.data)


class NoteSetTests(EligibleSetCase):
    """A superuser-owned agent with a coordinator grant keeps CAP_COORDINATE after its account drops to viewer, but no
    longer has note eligibility (codexrev, a4 MUST-2)."""

    def setUp(self):
        super().setUp()
        self.ids.setdefault('root', None)
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (self.project, self.admin_user_id()), {'role': 'coordinator'},
                                           token=self.admin).status)
        made = self.request('POST', '/v1/agents', {'name': 'Rootbot', 'working_directory': '/home/x/rootbot',
                                                   'projects': [self.project]}, token=self.admin)
        self.assertEqual(201, made.status, made.data)
        self.root_agent, self.root_agent_id = made.data['credential']['secret'], made.data['agent']['id']
        self.assertEqual(200, self.grant(self.root_agent_id).status)

    def admin_user_id(self):
        return self.service.authenticate(self.admin).user_id

    def notes_projects_of_a_coordinator_wait(self):
        asked = []
        with mock.patch.object(self.service, 'unsettled_notes_to',
                               lambda projects: asked.append(sorted(projects)) or []), \
                mock.patch.object(self.service, 'note_projects', side_effect=AssertionError('read afresh')):
            answer = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=self.root_agent)
        self.assertEqual(200, answer.status, answer.data)
        return asked

    def drop_to_viewer(self):
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (self.project, self.admin_user_id()), {'role': 'viewer'},
                                           token=self.admin).status)

    def test_the_notes_reader_uses_the_phase_set(self):
        self.assertEqual([[self.project]], self.notes_projects_of_a_coordinator_wait())

    def test_note_eligibility_alone_changes_the_scope_and_the_reader(self):
        before = self.scope(self.root_agent)
        self.drop_to_viewer()
        after = self.scope(self.root_agent)
        self.assertEqual(before[2], after[2])                       # the capabilities are the same...
        self.assertNotEqual(before, after)                          # ...but the note set changed
        self.assertEqual([[]], self.notes_projects_of_a_coordinator_wait())

    def test_note_eligibility_lost_after_the_reply_drops_the_stamp(self):
        principal = self.service.authenticate(self.root_agent, private_activity=True)
        binding = self.service.wait_binding(self.service.agent_wait_authority(principal)[1], 'worker')
        credential_id = principal.credential_id
        with self.service.store.lock:
            credential = self.service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()
        before = self.last_used(credential_id)
        self.assertTrue(self.service.accept_wait_activity(principal, binding))
        self.drop_to_viewer()
        with self.service.store.lock:
            self.service._flush_activity(wait=0.0)
        self.assertEqual(before, self.last_used(credential_id))

    def test_the_cap_is_part_of_the_set(self):
        with mock.patch.object(http_auth, 'NOTE_PROJECTS_MAX', 0):
            self.assertEqual((), self.scope(self.root_agent)[5])
        self.assertEqual((self.project,), self.scope(self.root_agent)[5])


class EmptyContributorTests(EligibleSetCase):
    def test_withdrawing_an_empty_projects_read_after_the_reply_drops_the_stamp(self):
        q = self.new_project('Quiet')                                   # readable, with no work at all
        self.assertEqual(200, self.member('cora', 'viewer', project=q).status)
        self.assign([self.project, q])
        principal = self.service.authenticate(self.agent, private_activity=True)
        binding = self.service.wait_binding(self.service.agent_wait_authority(principal)[1], 'worker')
        self.assertIn(q, binding[3])                          # the worker form used Q's (empty) read
        credential_id = principal.credential_id
        with self.service.store.lock:
            credential = self.service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()
        before = self.last_used(credential_id)
        self.assertTrue(self.service.accept_wait_activity(principal, binding))
        self.assertEqual(200, self.request('DELETE', '/v1/projects/%s/members/%s' % (q, self.ids['cora']),
                                           token=self.tokens['olive']).status)
        with self.service.store.lock:
            self.service._flush_activity(wait=0.0)
        self.assertEqual(before, self.last_used(credential_id))


for name in unittest.defaultTestLoader.getTestCaseNames(test_coordinator_grant.Grants):
    for case in (EligibleSetCase, ArchiveTests, NoteSetTests, EmptyContributorTests):
        if name not in vars(case) and name.startswith('test_'):
            setattr(case, name, None)

if __name__ == '__main__':
    unittest.main()
