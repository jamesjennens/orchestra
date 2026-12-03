"""kittrial-5bb.592 r5: pins on the Agents page's direct read, through the service and the endpoint backend.

- PM b: only the projects the caller may read reach the direct read (and its index rebuild), fixed before any read.
- V1: a superuser demoted while the direct read runs gets 403 and nothing of another owner's agent, as on the work
  path (.596 r2's pin), though the queue came from the direct read.
- PM e: a direct read that fails, or answers nothing for a project, sends it to the work path, and the page answers
  complete:false; a direct snapshot is used without a `work` call, and the page answers complete:true.
- V2: a project's database is read from its own metadata and must match agent_page_direct.DATABASE_NAME; a project
  whose database is invalid, or shared with another project, is not read directly.
"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin  # noqa: E402
import http_service  # noqa: E402
import test_agent_attention as attention  # noqa: E402


class DirectPins(attention.EndpointAttentionTests):
    def page(self, token=None):
        self.calls.clear()
        return self.request('GET', '/v1/agents?limit=20', token=token or self.people['alex'])

    def work_calls(self):
        return [c for c in self.calls if c[0] == 'work']

    def snapshot(self):
        return self.backend.review_queue(self.project, stop_if_over_bound=True)

    def test_only_the_projects_the_caller_may_read_reach_the_direct_read(self):
        beta = self.create_project(self.admin, 'Beta')
        user = self.service.authenticate(self.people['alex']).user_id
        added = self.request('PUT', '/v1/projects/%s/members/%s' % (beta, user), {'role': 'contributor'},
                             token=self.admin)
        self.assertIn(added.status, (200, 201), added.data)
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'projects': [self.project, beta]},
                               token=self.people['alex'])
        self.assertEqual(200, changed.status, changed.data)
        with self.service.store.lock:
            self.service.state['memberships'][beta].pop(user)
            self.service.store.save()
        with patch.object(self.backend, 'agent_page_direct', create=True, return_value={}) as direct, \
                patch.object(self.backend, 'agent_page_prepare', create=True, return_value={}) as prepare:
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([[self.project]], [list(c.args[0]) for c in direct.call_args_list])
        self.assertEqual([[self.project]], [list(c.args[0]) for c in prepare.call_args_list])

    def test_a_superuser_demoted_during_the_direct_read_gets_403(self):
        snapshot = self.snapshot()
        admin_id = self.service.authenticate(self.admin).user_id

        def demote(project_ids):
            with self.service.store.lock:
                self.service.state['users'][admin_id]['superuser'] = False
            return {pid: snapshot for pid in project_ids}
        with patch.object(self.backend, 'agent_page_direct', create=True, side_effect=demote):
            answer = self.page(self.admin)
        self.assertEqual(403, answer.status, answer.data)
        body = json.dumps(answer.data)
        self.assertNotIn(self.agent_id, body)
        self.assertNotIn('/home/alex/kestrel', body)

    def test_a_direct_snapshot_is_used_without_a_work_call(self):
        worked = self.page()
        self.assertEqual(200, worked.status, worked.data)
        snapshot = self.snapshot()
        with patch.object(self.backend, 'agent_page_direct', create=True,
                          side_effect=lambda pids: {pid: snapshot for pid in pids}):
            answer = self.page()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([], self.work_calls())
        self.assertIs(True, answer.data['complete'])
        counts = lambda data: [a['attention']['counts'] for a in data['items']]
        self.assertEqual(counts(worked.data), counts(answer.data))

    def test_a_failed_or_empty_direct_read_falls_back_visibly(self):
        for name, effect in (('raises', RuntimeError('dolt went away')), ('answers none', lambda pids: {}),
                             ('answers None', lambda pids: {pid: None for pid in pids})):
            with self.subTest(name), \
                    patch.object(self.backend, 'agent_page_direct', create=True, side_effect=effect):
                answer = self.page()
                self.assertEqual(200, answer.status, answer.data)
                self.assertIs(False, answer.data['complete'])
                self.assertTrue(self.work_calls())
                self.assertGreater(answer.data['items'][0]['attention']['counts']['claimable'], 0)

    def test_the_database_must_be_valid_and_the_projects_own(self):
        beta = self.create_project(self.admin, 'Beta')
        names = {}
        real = admin.project_metadata_document

        def metadata(root, pid):
            document = dict(real(root, pid) or {})
            if pid in names:
                document['dolt_database'] = names[pid]
            return document
        with patch.object(admin, 'project_metadata_document', side_effect=metadata):
            for case, given, expected in (
                    ('each its own', {self.project: 'alpha_db', beta: 'beta_db'}, {self.project, beta}),
                    ('invalid name', {self.project: 'alpha`; DROP', beta: 'beta_db'}, {beta}),
                    ('upper case', {self.project: 'Alpha', beta: 'beta_db'}, {beta}),
                    ('missing', {self.project: None, beta: 'beta_db'}, {beta}),
                    ('shared', {self.project: 'same_db', beta: 'same_db'}, set())):
                with self.subTest(case):
                    names.clear(); names.update(given)
                    found = self.backend._direct_candidates([self.project, beta])
                    self.assertEqual(expected, set(found))
                    for pid, (_path, database, _fp) in found.items():
                        self.assertEqual(given[pid], database)


for name in unittest.defaultTestLoader.getTestCaseNames(attention.EndpointAttentionTests):
    if name not in DirectPins.__dict__:
        setattr(DirectPins, name, None)


if __name__ == '__main__':
    unittest.main()
