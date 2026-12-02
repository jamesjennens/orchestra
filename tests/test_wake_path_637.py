"""kittrial-5bb.637 Slice 1 tests: named review requests, .606 scoping/actionable split,
reassignment-away stop signal, last_write_at, dedicated wake-status sidecar & NOT AWAKE,
non-widening field boundaries, and wake latency metrics.
"""
import unittest
from test_http_service import ServerHarness


class WakePathProjectionTests(ServerHarness):
    """Fail-on-main tests #2-#5 + last_write_at (Slice 1 Commit 2)."""

    def _setup_project_and_agents(self):
        admin = self.admin_token()
        pid = self.create_project(admin, 'WakeProj')

        def make_agent(name, role='worker'):
            ra = self.request('POST', '/v1/agents', {
                'name': name, 'role': role, 'projects': [pid],
                'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
            }, token=admin)
            self.assertEqual(201, ra.status, ra.data)
            aid = ra.data['agent']['id']
            actor = ra.data['agent']['actor']
            rc = self.request('POST', f'/v1/agents/{aid}/credentials', {
                'label': 'k', 'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
            }, token=admin)
            self.assertEqual(201, rc.status, rc.data)
            tok = (rc.data.get('token') or rc.data.get('secret')
                   or (rc.data.get('credential') or {}).get('token')
                   or (rc.data.get('credential') or {}).get('secret'))
            return aid, actor, tok

        # Create a second human owner so independence checks pass for reviews
        other_uid = self.create_account(admin, 'other-dev', 'OtherPass!12345')
        rm = self.request('PUT', f'/v1/projects/{pid}/members/{other_uid}',
                          {'role': 'contributor'}, token=admin)
        self.assertEqual(200, rm.status, rm.data)
        other_tok, _, _ = self.login('other-dev', 'OtherPass!12345')

        w_aid, w_actor, w_tok = make_agent('w-lane', 'worker')
        r_aid, r_actor, r_tok = make_agent('r-lane', 'reviewer')
        o_aid, o_actor, o_tok = make_agent('opus-lane', 'reviewer')
        return admin, pid, (w_aid, w_actor, w_tok), (r_aid, r_actor, r_tok), (o_aid, o_actor, o_tok), other_uid

    def test_worker_me_next_and_wait_surface_named_review_request(self):
        """Test #2: role='worker' receives named pending_review_requests on both /me/next and /me/wait."""
        _admin, pid, (_, w_actor, w_tok), _, (_, o_actor, _), other_uid = self._setup_project_and_agents()
        tid_w = f'{pid}-t-rev-w'
        tid_o = f'{pid}-t-rev-o'
        self.backend.state['tasks'][tid_w] = {
            'id': tid_w, 'project_id': pid, 'title': 'Review for worker',
            'status': 'in_progress', 'assignee': other_uid, 'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-w', 'reviewer': w_actor, 'contribution': 'c1'}],
        }
        self.backend.state['tasks'][tid_o] = {
            'id': tid_o, 'project_id': pid, 'title': 'Review for opus',
            'status': 'in_progress', 'assignee': other_uid, 'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-o', 'reviewer': o_actor, 'contribution': 'c2'}],
        }

        rn = self.request('GET', '/v1/agents/me/next', token=w_tok)
        self.assertEqual(200, rn.status, rn.data)
        named = [a for a in rn.data['next_actions'] if a['kind'] == 'review-requested']
        self.assertEqual([tid_w], [a['task'] for a in named])
        self.assertTrue(named[0]['actionable'])
        self.assertEqual(1, rn.data['attention']['counts']['review_requested'])

        rw = self.request('GET', '/v1/agents/me/wait', token=w_tok)
        self.assertEqual(200, rw.status, rw.data)
        self.assertEqual([tid_w], [i['task'] for i in rw.data['items']])
        self.assertEqual('you', rw.data['items'][0]['whose_move'])

    def test_reviewer_me_next_excludes_reviews_named_for_other_reviewers(self):
        """Test #3 (.606): reviewer-role agent is NOT offered deliveries named for another reviewer."""
        _admin, pid, (_, w_actor, _), (_, r_actor, r_tok), (_, o_actor, _), other_uid = self._setup_project_and_agents()
        tid_o = f'{pid}-t-for-opus'
        tid_r = f'{pid}-t-for-r'
        tid_open = f'{pid}-t-unassigned-rev'
        self.backend.state['tasks'][tid_o] = {
            'id': tid_o, 'project_id': pid, 'title': 'Opus review',
            'status': 'in_progress', 'assignee': other_uid, 'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-o', 'reviewer': o_actor, 'contribution': 'c1'}],
        }
        self.backend.state['tasks'][tid_r] = {
            'id': tid_r, 'project_id': pid, 'title': 'R review',
            'status': 'in_progress', 'assignee': other_uid, 'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-r', 'reviewer': r_actor, 'contribution': 'c2'}],
        }
        self.backend.state['tasks'][tid_open] = {
            'id': tid_open, 'project_id': pid, 'title': 'Open review',
            'status': 'in_progress', 'assignee': other_uid, 'review_state': 'awaiting-review',
            'pending_review_requests': [],
        }

        rn = self.request('GET', '/v1/agents/me/next', token=r_tok)
        self.assertEqual(200, rn.status, rn.data)
        tasks = [a['task'] for a in rn.data['next_actions']]
        self.assertIn(tid_r, tasks)
        self.assertIn(tid_open, tasks)
        self.assertNotIn(tid_o, tasks)

    def test_me_next_actionable_vs_waiting_on_others_split_and_last_write_at(self):
        """Test #4 (.606): held waiting-on-others tasks carry actionable=False; last_write_at updates on kit write."""
        admin, pid, (_, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        self.backend.state['tasks'][f'{pid}-t-ar'] = {
            'id': f'{pid}-t-ar', 'project_id': pid, 'title': 'Delivered awaiting review',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'awaiting-review',
        }
        self.backend.state['tasks'][f'{pid}-t-ai'] = {
            'id': f'{pid}-t-ai', 'project_id': pid, 'title': 'Approved awaiting integration',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'awaiting-integration',
        }
        rn = self.request('GET', '/v1/agents/me/next', token=w_tok)
        self.assertEqual(200, rn.status, rn.data)
        by_task = {a['task']: a for a in rn.data['next_actions']}
        self.assertIs(False, by_task[f'{pid}-t-ar']['actionable'])
        self.assertIs(False, by_task[f'{pid}-t-ai']['actionable'])
        self.assertEqual(0, rn.data['attention']['counts']['actionable'])
        self.assertEqual(2, rn.data['attention']['counts']['waiting_on_others'])
        self.assertIsNone(rn.data['last_write_at'])

        # Worker posts a comment (as if via terminal curl/client.py) -> last_write_at advances
        rc = self.request('POST', f'/v1/projects/{pid}/tasks/{pid}-t-ar/comments',
                          {'text': 'Note from CLI'}, token=w_tok, key='cli-note-1')
        self.assertEqual(201, rc.status, rc.data)
        rn2 = self.request('GET', '/v1/agents/me/next', token=w_tok)
        self.assertEqual(200, rn2.status, rn2.data)
        self.assertIsInstance(rn2.data['last_write_at'], str)

    def test_reassignment_away_surfaces_on_me_next_and_wait_and_clears_on_ack(self):
        """Test #5: reassignment away wakes previous worker immediately and clears once acknowledged."""
        _admin, pid, (_, w_actor, w_tok), _, (_, o_actor, _), _ = self._setup_project_and_agents()
        tid = f'{pid}-t-reassigned'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Moved task',
            'status': 'in_progress', 'assignee': o_actor, 'review_state': 'none',
            'assignment_notices': [{
                'operation_id': 'assign-op-1',
                'project': pid,
                'task': tid,
                'assigned_by': 'coord-1',
                'from': w_actor,
                'to': o_actor,
                'at': '2026-12-01T10:00:00Z',
                'reason': 'Reassigned for load balancing',
            }],
        }

        rn = self.request('GET', '/v1/agents/me/next', token=w_tok)
        self.assertEqual(200, rn.status, rn.data)
        ra_acts = [a for a in rn.data['next_actions'] if a['kind'] == 'reassigned-away']
        self.assertEqual([tid], [a['task'] for a in ra_acts])
        self.assertTrue(ra_acts[0]['actionable'])
        self.assertEqual('assign-op-1', ra_acts[0]['notice_id'])
        self.assertEqual(1, rn.data['attention']['counts']['reassigned_away'])

        rw = self.request('GET', '/v1/agents/me/wait', token=w_tok)
        self.assertEqual(200, rw.status, rw.data)
        self.assertEqual([tid], [i['task'] for i in rw.data['items']])
        self.assertEqual('reassigned-away', rw.data['items'][0]['review_state'])

        # Worker acknowledges stop with a comment -> notice clears from /me/next and /me/wait
        ack = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments',
                           {'text': 'Stopped work per reassignment'}, token=w_tok, key='ack-reassign-1')
        self.assertEqual(201, ack.status, ack.data)
        rn2 = self.request('GET', '/v1/agents/me/next', token=w_tok)
        self.assertEqual([], [a for a in rn2.data['next_actions'] if a['kind'] == 'reassigned-away'])
        rw2 = self.request('GET', '/v1/agents/me/wait', token=w_tok)
        self.assertEqual([], rw2.data['items'])


if __name__ == '__main__':
    unittest.main()
