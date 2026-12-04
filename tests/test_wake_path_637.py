"""kittrial-5bb.637 Slice 1 tests: named review requests, .606 scoping/actionable split,
reassignment-away stop signal, last_write_at, dedicated wake-status sidecar & NOT AWAKE,
non-widening field boundaries, and wake latency metrics.
"""
import json
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from test_http_service import ServerHarness
import waits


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

    def _wake_payload(self, **overrides):
        base = {
            'client_kind': 'vscode-bridge',
            'bridge_version': '0.14.17',
            'watching': True,
            'on_work': 'submit',
            'max_wakes_per_hour': 12,
            'poll_seconds': 20,
            'status': 'awake',
            'reason': None,
            'last_wake_at': None,
            'last_wake_fp': None,
            'last_tool_at': None,
        }
        base.update(overrides)
        return base

    def test_wake_status_sidecar_and_not_awake_all_reasons(self):
        """Test #6: dedicated wake-status sidecar, no http-state.json bloat, 300s throttle,
        503 on lock contention, and every NOT AWAKE reason incl. reused last_seen_at heartbeat-missing.
        """
        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        audit_before = len(self.service.state.get('audit') or [])

        # 1. Valid POST writes dedicated sidecar outside http-state.json and emits zero audit events
        r1 = self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(), token=w_tok)
        self.assertEqual(200, r1.status, r1.data)
        self.assertIs(True, r1.data['wrote'])
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        self.assertTrue(sidecar_path.is_file(), f'Expected sidecar at {sidecar_path}')
        self.assertEqual(audit_before, len(self.service.state.get('audit') or []))
        state_disk = json.loads(self.service.store.path.read_text(encoding='utf-8'))
        self.assertNotIn('wake_status', json.dumps(state_disk))

        # 2. Identical payload within 300s is throttled (wrote=False)
        r2 = self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(), token=w_tok)
        self.assertEqual(200, r2.status, r2.data)
        self.assertIs(False, r2.data['wrote'])

        # 3. Validation errors -> 422
        rbad = self.request('POST', '/v1/agents/me/wake-status',
                            self._wake_payload(extra_bogus=1), token=w_tok)
        self.assertEqual(422, rbad.status, rbad.data)
        rbad2 = self.request('POST', '/v1/agents/me/wake-status',
                             self._wake_payload(status='not-awake', reason=None), token=w_tok)
        self.assertEqual(422, rbad2.status, rbad2.data)

        # 4. Lock contention -> 503 with Retry-After (capability-checked POSIX flock or Windows msvcrt)
        try:
            import fcntl as _fcntl
            has_flock = all(hasattr(_fcntl, a) for a in ('flock', 'LOCK_EX', 'LOCK_NB', 'LOCK_UN'))
        except ImportError:
            _fcntl = None
            has_flock = False
        try:
            import msvcrt as _msvcrt
            has_msvcrt = all(hasattr(_msvcrt, a) for a in ('locking', 'LK_NBLCK', 'LK_UNLCK'))
        except ImportError:
            _msvcrt = None
            has_msvcrt = False
        if has_flock or has_msvcrt:
            wstore = self.service.__dict__['_wake_status_store']
            old_budget = wstore.lock_budget
            wstore.lock_budget = 0.05
            lock_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.lock'
            lfd = open(lock_path, 'a+b')
            locked = False
            try:
                if has_flock:
                    _fcntl.flock(lfd.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                    locked = True
                else:
                    lfd.seek(0)
                    _msvcrt.locking(lfd.fileno(), _msvcrt.LK_NBLCK, 1)
                    locked = True
                rbusy = self.request('POST', '/v1/agents/me/wake-status',
                                     self._wake_payload(watching=False, status='not-awake', reason='watch-off'),
                                     token=w_tok)
                self.assertEqual(503, rbusy.status, rbusy.data)
                self.assertEqual('15', rbusy.headers.get('retry-after'))
            finally:
                if locked:
                    if has_flock:
                        _fcntl.flock(lfd.fileno(), _fcntl.LOCK_UN)
                    else:
                        lfd.seek(0)
                        _msvcrt.locking(lfd.fileno(), _msvcrt.LK_UNLCK, 1)
                lfd.close()
                wstore.lock_budget = old_budget

        # 5. Explicit & settings-derived NOT AWAKE reasons surface on GET /v1/agents/{aid}
        for payload, expected_reason in [
            (self._wake_payload(status='not-awake', reason='window-closed'), 'window-closed'),
            (self._wake_payload(watching=False, status='awake', reason=None), 'watch-off'),
            (self._wake_payload(on_work='notify', status='awake', reason=None), 'auto-wake-disabled'),
            (self._wake_payload(max_wakes_per_hour=0, status='awake', reason=None), 'auto-wake-disabled'),
            (self._wake_payload(status='not-awake', reason='wake-held-window-focused'), 'wake-held-window-focused'),
            (self._wake_payload(status='not-awake', reason='wake-held-recent-focus'), 'wake-held-recent-focus'),
            (self._wake_payload(status='not-awake', reason='copilot-unavailable'), 'copilot-unavailable'),
            (self._wake_payload(status='not-awake', reason='chat-new-session-unavailable'), 'chat-new-session-unavailable'),
            (self._wake_payload(status='not-awake', reason='copilot-no-response'), 'copilot-no-response'),
        ]:
            rp = self.request('POST', '/v1/agents/me/wake-status', payload, token=w_tok)
            self.assertEqual(200, rp.status, rp.data)
            rg = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
            self.assertEqual(200, rg.status, rg.data)
            self.assertEqual('not-awake', rg.data['wake']['wake_state'], expected_reason)
            self.assertEqual(expected_reason, rg.data['wake']['wake_reason'])
            self.assertEqual('not-awake', rg.data['attention']['state'])
            self.assertIsInstance(rg.data['wake']['not_awake_since'], str)

        # 6. Server-detected copilot-no-response: actionable task + last_wake_at > 10 min ago + no write
        stale_wake = (datetime.now(timezone.utc) - timedelta(minutes=12)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.backend.state['tasks'][f'{pid}-t-stale'] = {
            'id': f'{pid}-t-stale', 'project_id': pid, 'title': 'Needs response',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        self.request('POST', '/v1/agents/me/wake-status',
                     self._wake_payload(status='awake', reason=None, last_wake_at=stale_wake),
                     token=w_tok)
        rg_cnr = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        self.assertEqual('not-awake', rg_cnr.data['wake']['wake_state'])
        self.assertEqual('copilot-no-response', rg_cnr.data['wake']['wake_reason'])

        # 7. Reused liveness signal (heartbeat-missing): last_seen_at & sidecar updated_at > 10 min ago
        old_iso = (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.request('POST', '/v1/agents/me/wake-status',
                     self._wake_payload(status='awake', reason=None, last_wake_at=None),
                     token=w_tok)
        # Age both last_seen_at and the sidecar's updated_at beyond 10 min
        with self.service.store.lock:
            self.service.state['agents'][w_aid]['last_seen_at'] = old_iso
        rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        rec['updated_at'] = old_iso
        sidecar_path.write_text(json.dumps(rec) + '\n', encoding='utf-8')
        wstore._cache.clear()
        rg_hb = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        self.assertEqual('not-awake', rg_hb.data['wake']['wake_state'])
        self.assertEqual('heartbeat-missing', rg_hb.data['wake']['wake_reason'])

    def test_not_awake_no_read_widening_and_project_agent_field_boundary(self):
        """Test #7: NO read widening on /lanes (0-task agents absent, scope='own' preserved),
        strict 5-field boundary on /projects/{pid}/agents (asserting 5 fields EXIST and private knobs ABSENT),
        and coordinator wait agent-not-awake trigger fires on held lane only.
        """
        admin, pid, (w_aid, w_actor, w_tok), (idle_aid, idle_actor, idle_tok), (c_aid, c_actor, c_tok), _ = \
            self._setup_project_and_agents()

        # Project owner (NOT owner of w-lane or idle-lane) + plain contributor
        po_uid = self.create_account(admin, 'proj-owner', 'ProjOwner!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{po_uid}',
                                           {'role': 'owner'}, token=admin).status)
        po_tok, _, _ = self.login('proj-owner', 'ProjOwner!12345')

        contrib_uid = self.create_account(admin, 'plain-contrib', 'Contrib!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{contrib_uid}',
                                           {'role': 'contributor'}, token=admin).status)
        contrib_tok, _, _ = self.login('plain-contrib', 'Contrib!12345')

        # Grant coordinator role to c_aid on pid so we can test coordinator wait
        rgc = self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin)
        self.assertEqual(200, rgc.status, rgc.data)

        # w_actor holds one task; idle_actor holds ZERO tasks
        tid = f'{pid}-t-held'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Held by w-lane',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }

        # Baseline coordinator wait while both are awake
        self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(status='awake'), token=w_tok)
        self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(status='awake'), token=idle_tok)
        cw_awake = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_awake.status, cw_awake.data)
        self.assertEqual([], cw_awake.data['triggers'].get('agent-not-awake') or [])
        fp_awake = cw_awake.data['fingerprint']

        # Both w_lane (held task) and idle_lane (0 tasks) go NOT AWAKE (window-closed)
        self.request('POST', '/v1/agents/me/wake-status',
                     self._wake_payload(status='not-awake', reason='window-closed'), token=w_tok)
        self.request('POST', '/v1/agents/me/wake-status',
                     self._wake_payload(status='not-awake', reason='window-closed'), token=idle_tok)

        # 1. /projects/{pid}/agents (as project owner): strictly the 5 fields EXIST; owner-private knobs ABSENT
        expected_fields = ('wake_state', 'wake_reason', 'not_awake_since', 'last_wake_at', 'bridge_version')
        rpa = self.request('GET', f'/v1/projects/{pid}/agents', token=po_tok)
        self.assertEqual(200, rpa.status, rpa.data)
        by_id = {item['id']: item for item in rpa.data['items']}
        for aid in (w_aid, idle_aid):
            item = by_id[aid]
            for field in expected_fields:
                self.assertIn(field, item, f'Missing justified field {field} on /projects/{{pid}}/agents')
            self.assertEqual('not-awake', item['wake_state'])
            self.assertEqual('window-closed', item['wake_reason'])
            self.assertIsInstance(item['not_awake_since'], str)
            self.assertEqual('0.14.17', item['bridge_version'])
            for forbidden_knob in ('on_work', 'max_wakes_per_hour', 'poll_seconds', 'watching', 'last_wake_fp', 'wake'):
                self.assertNotIn(forbidden_knob, item, f'Owner-private knob {forbidden_knob} leaked')

        # Single-agent /projects/{pid}/agents/{aid} has same 5-field boundary
        rpa1 = self.request('GET', f'/v1/projects/{pid}/agents/{w_aid}', token=po_tok)
        self.assertEqual(200, rpa1.status, rpa1.data)
        for field in expected_fields:
            self.assertIn(field, rpa1.data['agent'])
        self.assertNotIn('on_work', rpa1.data['agent'])

        # 2. /projects/{pid}/lanes (as project owner): w_actor enriched, 0-task idle_actor ABSENT (no read widening!)
        rl = self.request('GET', f'/v1/projects/{pid}/lanes', token=po_tok)
        self.assertEqual(200, rl.status, rl.data)
        lanes_by_actor = {row['actor']: row for row in rl.data['items']}
        self.assertIn(w_actor, lanes_by_actor)
        self.assertNotIn(idle_actor, lanes_by_actor, '0-task agent must NEVER be added to /lanes')
        self.assertIs(True, lanes_by_actor[w_actor]['agent_not_awake'])
        self.assertEqual('window-closed', lanes_by_actor[w_actor]['wake_reason'])
        self.assertEqual(1, (rl.data.get('flags') or {}).get('agent_not_awake'))

        # 3. /projects/{pid}/lanes (as plain contributor): scope='own' must NOT see w_actor
        rl_c = self.request('GET', f'/v1/projects/{pid}/lanes', token=contrib_tok)
        self.assertEqual(200, rl_c.status, rl_c.data)
        self.assertEqual('own', rl_c.data['scope'])
        self.assertNotIn(w_actor, [row['actor'] for row in rl_c.data['items']])

        # 4. Coordinator wait surfaces agent-not-awake for held lane w_actor ONLY and moves fingerprint
        cw_na = self.request('GET', f'/v1/agents/me/wait?form=coordinator&since={fp_awake}', token=c_tok)
        self.assertEqual(200, cw_na.status, cw_na.data)
        self.assertIs(True, cw_na.data['changed'])
        na_rows = cw_na.data['triggers']['agent-not-awake']
        self.assertEqual([w_actor], [r['actor'] for r in na_rows])
        self.assertEqual('window-closed', na_rows[0]['reason'])

        # Clearing w_lane back to awake restores exact baseline fingerprint
        self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(status='awake'), token=w_tok)
        cw_back = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(fp_awake, cw_back.data['fingerprint'])

    def test_wake_latency_metrics_records_event_to_first_write(self):
        """Test #8: live HTTP event->poll->dispatch->write episode + 20x5=100 episodes exact p50/p95/max + auth."""
        admin, pid, (w_aid, w_actor, w_tok), _, _, other_uid = self._setup_project_and_agents()
        tid = f'{pid}-t-lat'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Latency tracked task',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }

        # Live end-to-end episode via HTTP routes: comment -> /me/next -> /me/wake-status -> worker comment
        r_ev = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments',
                            {'text': 'Coordinator direction'}, token=admin, key='lat-dir-1')
        self.assertEqual(201, r_ev.status, r_ev.data)
        self.assertEqual(200, self.request('GET', '/v1/agents/me/next', token=w_tok).status)
        now_z = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status',
                                           self._wake_payload(last_wake_at=now_z), token=w_tok).status)
        r_fw = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments',
                            {'text': 'Worker ack'}, token=w_tok, key='lat-ack-1')
        self.assertEqual(201, r_fw.status, r_fw.data)

        rm1 = self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=admin)
        self.assertEqual(200, rm1.status, rm1.data)
        self.assertEqual(1, rm1.data['by_kind']['comment-or-note']['completed'])
        ep0 = rm1.data['recent'][-1]
        self.assertEqual('completed', ep0['outcome'])
        self.assertIsNotNone(ep0['t_event'])
        self.assertIsNotNone(ep0['t_polled'])
        self.assertIsNotNone(ep0['t_dispatched'])
        self.assertIsNotNone(ep0['t_first_write'])
        self.assertIsInstance(ep0['latency_ms'], int)

        # Auth boundaries: plain worker gets 403 on project wake-metrics; non-owner gets 404 on agent wake-metrics
        self.assertEqual(403, self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=w_tok).status)
        other_tok, _, _ = self.login('other-dev', 'OtherPass!12345')
        self.assertEqual(403, self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=other_tok).status)
        self.assertEqual(404, self.request('GET', f'/v1/agents/{w_aid}/wake-metrics', token=other_tok).status)

        # Record 20 deterministic episodes x 5 kinds = 100 episodes on a fresh project and verify exact percentiles
        import wake_metrics
        pid2 = self.create_project(admin, 'WakeMetrics100')
        pdir2 = self.service.store.path.parent / 'wake-metrics' / pid2
        base_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        expected_durs = {}
        for k_idx, kind in enumerate(wake_metrics.EVENT_KINDS):
            durs = []
            for i in range(1, 21):
                dur_ms = (k_idx + 1) * 1000 + i * 250
                durs.append(dur_ms)
                t0 = base_dt + timedelta(seconds=k_idx * 100 + i)
                t1 = t0 + timedelta(milliseconds=dur_ms)
                task_id = f'{pid2}-t-{k_idx}-{i}'
                wake_metrics.record_event(pdir2, project=pid2, task=task_id, agent_id=w_aid,
                                          event_kind=kind, t_event=t0)
                wake_metrics.mark_polled(pdir2, project=pid2, agent_id=w_aid, tasks=[task_id],
                                         t_polled=t0 + timedelta(milliseconds=100))
                wake_metrics.mark_dispatched(pdir2, project=pid2, agent_id=w_aid,
                                             t_dispatched=t0 + timedelta(milliseconds=200))
                wake_metrics.mark_first_write(pdir2, project=pid2, task=task_id, agent_id=w_aid,
                                              t_first_write=t1)
            expected_durs[kind] = durs

        rm2 = self.request('GET', f'/v1/projects/{pid2}/wake-metrics', token=admin)
        self.assertEqual(200, rm2.status, rm2.data)
        self.assertEqual(100, rm2.data['total_episodes'])
        self.assertEqual(100, rm2.data['completed_episodes'])
        for kind, durs in expected_durs.items():
            stats = rm2.data['by_kind'][kind]
            self.assertEqual(20, stats['completed'])
            self.assertEqual(waits.nearest_rank_percentile(durs, 50), stats['p50_ms'])
            self.assertEqual(waits.nearest_rank_percentile(durs, 95), stats['p95_ms'])
            self.assertEqual(max(durs), stats['max_ms'])

        # Owner read of agent wake-metrics succeeds
        rma = self.request('GET', f'/v1/agents/{w_aid}/wake-metrics', token=admin)
        self.assertEqual(200, rma.status, rma.data)
        self.assertGreaterEqual(rma.data['completed_episodes'], 1)


class NearestRankPercentileTests(unittest.TestCase):
    def test_nearest_rank_percentile_shared_helper(self):
        self.assertIsNone(waits.nearest_rank_percentile([], 50))
        self.assertEqual(42, waits.nearest_rank_percentile([42], 95))
        vals = list(range(10, 210, 10))  # 20 values: 10..200
        self.assertEqual(100, waits.nearest_rank_percentile(reversed(vals), 50))
        self.assertEqual(190, waits.nearest_rank_percentile(reversed(vals), 95))
        self.assertEqual(200, waits.nearest_rank_percentile(vals, 100))
        # Non-exact ranks must use ceiling (nearest-rank), not floor:
        self.assertEqual(30, waits.nearest_rank_percentile([10, 20, 30, 40, 50], 50))
        self.assertEqual(100, waits.nearest_rank_percentile(list(range(10, 110, 10)), 95))


class WakePathR2ReassignAndNamedReviewTests(ServerHarness):
    """Fail-on-r1 regression tests for codexrev M7 (durable reassignment ack) and M11 (shared named-review predicate)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_m7_durable_history_clears_reassigned_away_notice(self):
        import http_service
        import task_assignment
        from types import SimpleNamespace
        notice = task_assignment.make_notice({
            'schema_version': 1, 'operation_id': 'op-m7-1', 'task': 'p-t',
            'expected_assignee': 'a', 'assignee': 'b', 'reason': 'handoff',
            'allow_pending_review': False, 'allow_held_slot': False,
        }, project='p', assigned_by='coord', at='2026-12-01T10:00:00Z')
        issue = {
            'id': 'p-t', 'assignee': 'b', 'status': 'in_progress',
            'comments': [{'id': 'c1', 'author': 'coord', 'text': task_assignment.body(notice)}],
        }
        handler = SimpleNamespace(backend=http_service.EndpointBackend.__new__(http_service.EndpointBackend))
        # Before former holder comments: notice is pending
        row_before = dict(issue, assignment_notices=task_assignment.notices(issue, 'p', None))
        self.assertIsNotNone(http_service.ApiHandler._reassigned_away_notice(handler, row_before, 'a'))
        self.assertFalse(row_before['assignment_notices']['items'][0]['acked_by_from'])
        # After former holder comments in durable history: BOTH acked_by_from AND direct comments clear STOP
        issue['comments'].append({
            'id': 'c2', 'author': 'a', 'text': 'Handoff acknowledged', 'created_at': '2026-12-01T10:05:00Z',
        })
        row_after = dict(issue, assignment_notices=task_assignment.notices(issue, 'p', None))
        self.assertTrue(row_after['assignment_notices']['items'][0]['acked_by_from'])
        self.assertIsNone(http_service.ApiHandler._reassigned_away_notice(handler, row_after, 'a'))
        # Even when queue_item carries only assignment_notices (canonical work projection, no comments list):
        row_queue_only = {
            'id': 'p-t', 'assignee': 'b', 'status': 'in_progress',
            'assignment_notices': row_after['assignment_notices']['items'],
        }
        self.assertIsNone(http_service.ApiHandler._reassigned_away_notice(handler, row_queue_only, 'a'))

    def test_m11_named_review_wait_matches_next_independence_and_prior_rec(self):
        admin, pid, (w_aid, w_actor, w_tok), (r_aid, r_actor, r_tok), _, other_uid = self._setup_project_and_agents()
        # r_actor and w_actor are sibling agents of the SAME owner (admin): NOT independent!
        t_sibling = f'{pid}-m11-sibling'
        self.backend.state['tasks'][t_sibling] = {
            'id': t_sibling, 'project_id': pid, 'title': 'Sibling delivery',
            'status': 'in_progress', 'assignee': r_actor,
            'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-sib', 'reviewer': w_actor, 'contribution': 'c-sib'}],
        }
        # Independent delivery already recommended by w_actor's party: also suppressed on BOTH next and wait
        other_tok, _, _ = self.login('other-dev', 'OtherPass!12345')
        created = self.request('POST', f'/v1/projects/{pid}/tasks', {'title': 'Already recommended'}, token=admin, key='m11-create-1')
        self.assertEqual(201, created.status, created.data)
        t_recd = (created.data.get('task') or created.data)['id']
        self.backend.state['tasks'][t_recd]['assignee'] = other_uid
        self.backend.state['tasks'][t_recd]['status'] = 'in_progress'
        r_c = self.request('POST', f'/v1/projects/{pid}/tasks/{t_recd}/reviews', {
            'operation': 'contribute', 'base_commit': '0' * 40, 'commit': '1' * 40,
            'bundle_sha256': 'a' * 64, 'summary': 'impl', 'supersedes': None,
        }, token=other_tok, key='m11-contrib-1')
        self.assertEqual(201, r_c.status, r_c.data)
        cid = (r_c.data.get('contribution') or r_c.data.get('record') or r_c.data).get('id')
        r_rec = self.request('POST', f'/v1/projects/{pid}/tasks/{t_recd}/reviews', {
            'operation': 'recommend', 'contribution': cid, 'commit': '1' * 40,
            'verdict': 'approve', 'summary': 'lgtm', 'items': [],
        }, token=w_tok, key='m11-rec-1')
        self.assertEqual(201, r_rec.status, r_rec.data)
        self.backend.state['tasks'][t_recd]['pending_review_requests'] = [
            {'request': 'rr-rec', 'reviewer': w_actor, 'contribution': cid}
        ]
        # Independent delivery with no prior recommendation: surfaced on BOTH next and wait
        t_valid = f'{pid}-m11-valid'
        self.backend.state['tasks'][t_valid] = {
            'id': t_valid, 'project_id': pid, 'title': 'Independent review',
            'status': 'in_progress', 'assignee': other_uid,
            'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-ok', 'reviewer': w_actor, 'contribution': 'c-ok'}],
        }
        nxt = self.request('GET', '/v1/agents/me/next', token=w_tok)
        wt = self.request('GET', '/v1/agents/me/wait', token=w_tok)
        self.assertEqual((nxt.status, wt.status), (200, 200))
        nxt_rev = [a.get('task') for a in nxt.data['next_actions'] if a.get('kind') == 'review-requested']
        wt_ids = [i.get('task') for i in wt.data['items']]
        self.assertEqual(nxt_rev, [t_valid])
        self.assertIn(t_valid, wt_ids)
        self.assertNotIn(t_sibling, wt_ids)
        self.assertNotIn(t_recd, wt_ids)


class WakePathR2VisibilityAndPrivacyTests(ServerHarness):
    """Fail-on-r1 regression tests for codexrev M3 (former-project metrics), M12 (project no-response), and S7 (CAP_READ queue)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_m3_agent_wake_metrics_intersects_caller_visible_projects(self):
        import wake_metrics
        admin = self.admin_token()
        owner_uid = self.create_account(admin, 'owner-m3', 'OwnerM3!12345')
        owner_tok, _, _ = self.login('owner-m3', 'OwnerM3!12345')
        p_keep = self.create_project(admin, 'KeepProj')
        p_lost = self.create_project(admin, 'LostProj')
        for p in (p_keep, p_lost):
            r = self.request('PUT', f'/v1/projects/{p}/members/{owner_uid}', {'role': 'owner'}, token=admin)
            self.assertEqual(200, r.status, r.data)
        # owner-m3 creates an agent with BOTH projects
        r_ag = self.request('POST', '/v1/agents', {
            'name': 'm3-agent', 'role': 'worker', 'projects': [p_keep, p_lost],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=owner_tok)
        self.assertEqual(201, r_ag.status, r_ag.data)
        aid = r_ag.data['agent']['id']
        # Record 1 episode in p_keep and 1 episode in p_lost
        for p in (p_keep, p_lost):
            pdir = self.service.store.path.parent / 'wake-metrics' / p
            wake_metrics.record_event(pdir, project=p, task=f'{p}-t1', agent_id=aid,
                                      event_kind='assignment', t_event='2026-12-01T10:00:00Z')
        # Before removal: owner sees both episodes (2)
        m_before = self.request('GET', f'/v1/agents/{aid}/wake-metrics', token=owner_tok)
        self.assertEqual(200, m_before.status, m_before.data)
        self.assertEqual(2, m_before.data['total_episodes'])
        # Remove owner-m3 from p_lost (agent's persisted projects list still holds p_lost!)
        r_del = self.request('DELETE', f'/v1/projects/{p_lost}/members/{owner_uid}', token=admin)
        self.assertEqual(200, r_del.status, r_del.data)
        # After removal: owner MUST ONLY see p_keep's episode (1), NEVER p_lost!
        m_after = self.request('GET', f'/v1/agents/{aid}/wake-metrics', token=owner_tok)
        self.assertEqual(200, m_after.status, m_after.data)
        self.assertEqual(1, m_after.data['total_episodes'])
        self.assertEqual([p_keep], [e['project'] for e in m_after.data['recent']])

    def test_m12_project_agent_views_match_owner_copilot_no_response(self):
        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        po_uid = self.create_account(admin, 'po-m12', 'PoM12!12345')
        po_tok, _, _ = self.login('po-m12', 'PoM12!12345')
        r_po = self.request('PUT', f'/v1/projects/{pid}/members/{po_uid}', {'role': 'owner'}, token=admin)
        self.assertEqual(200, r_po.status, r_po.data)
        # Give w_actor actionable work in pid
        tid = f'{pid}-m12-act'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Actionable work',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        now_dt = datetime.now(timezone.utc)
        old_wake = (now_dt - timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        r_ws = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 12,
            'poll_seconds': 30, 'status': 'awake', 'reason': None,
            'last_wake_at': old_wake, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)
        owner_view = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        proj_list = self.request('GET', f'/v1/projects/{pid}/agents', token=po_tok)
        proj_detail = self.request('GET', f'/v1/projects/{pid}/agents/{w_aid}', token=po_tok)
        self.assertEqual((owner_view.status, proj_list.status, proj_detail.status), (200, 200, 200))
        self.assertEqual('copilot-no-response', owner_view.data['wake']['wake_reason'])
        item = next(x for x in proj_list.data['items'] if x['id'] == w_aid)
        self.assertEqual('not-awake', item['wake_state'])
        self.assertEqual('copilot-no-response', item['wake_reason'])
        self.assertEqual('not-awake', proj_detail.data['agent']['wake_state'])
        self.assertEqual('copilot-no-response', proj_detail.data['agent']['wake_reason'])
        # Strict 5-field privacy boundary preserved
        self.assertNotIn('on_work', item)
        self.assertNotIn('watching', proj_detail.data['agent'])

    def test_s7_public_project_queue_strips_routing_only_fields(self):
        admin, pid, (_, w_actor, _), _, _, other_uid = self._setup_project_and_agents()
        other_tok, _, _ = self.login('other-dev', 'OtherPass!12345')
        tid = f'{pid}-s7-q'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Queue task',
            'status': 'in_progress', 'assignee': other_uid, 'review_state': 'awaiting-review',
            'pending_review_requests': [{'request': 'rr-s7', 'reviewer': w_actor, 'contribution': 'c-s7', 'summary': 'private'}],
            'assignment_notices': [{'operation_id': 'op-s7', 'from': w_actor, 'to': other_uid, 'reason': 'internal'}],
        }
        q = self.request('GET', f'/v1/projects/{pid}/queue', token=other_tok)
        self.assertEqual(200, q.status, q.data)
        row = next(x for x in q.data['items'] if x['id'] == tid)
        self.assertNotIn('pending_review_requests', row)
        self.assertNotIn('assignment_notices', row)


class WakePathR2SidecarFilesTests(unittest.TestCase):
    """Fail-on-r1 regression tests for codexrev M8 (short write + no-fcntl exclusion), M9 (dir boundary), S1 (422 enum types), S2 (cache coherence)."""

    def _payload(self, **overrides):
        base = {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake',
        }
        base.update(overrides)
        return base

    def test_m8_short_write_loops_and_failed_write_discards_temp(self):
        import tempfile, os, wake_status as ws, wake_metrics as wm
        from unittest.mock import patch
        real_write = os.write
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s = ws.WakeStatusStore(root)
            s.write('a', self._payload())
            wm.record_event(root, project='p', task='t1', agent_id='a', event_kind='assignment')
            # Partial os.write (half buffer per call) MUST loop and publish complete valid JSON
            with patch.object(os, 'write', side_effect=lambda fd, b: real_write(fd, b[:max(1, len(b) // 2)])):
                s.write('a', self._payload(watching=False))
                wm.record_event(root, project='p', task='t2', agent_id='a', event_kind='assignment')
            rec = ws.WakeStatusStore(root).read('a')
            self.assertIsNotNone(rec)
            self.assertFalse(rec['watching'])
            self.assertEqual(2, len(wm.load_entries(root, 'p')))
            # Zero-byte os.write MUST fail cleanly, discard temp file, and keep previous valid sidecar intact
            with patch.object(os, 'write', return_value=0):
                with self.assertRaises(OSError):
                    s.write('a', self._payload(watching=True))
                with self.assertRaises(OSError):
                    wm.record_event(root, project='p', task='t3', agent_id='a', event_kind='assignment')
            self.assertFalse(ws.WakeStatusStore(root).read('a')['watching'])
            self.assertEqual(2, len(wm.load_entries(root, 'p')))
            self.assertEqual([], list((root / ws.DIRECTORY).glob('*.tmp')))
            self.assertEqual([], list((root / wm.DIRECTORY).glob('*.tmp')))

    def test_m8_no_fcntl_concurrent_writers_preserve_all_events(self):
        import os, tempfile, sys, subprocess, types, wake_status as ws, wake_metrics as wm
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Without EITHER fcntl OR msvcrt: refuse BEFORE acknowledging any write and
            # leave zero cwd-relative or sidecar .excl markers (r3 M8).
            cwd_before = os.getcwd()
            other_cwd = root / 'other_cwd'
            other_cwd.mkdir()
            try:
                os.chdir(other_cwd)
                with patch.dict(sys.modules, {'fcntl': None, 'msvcrt': None}):
                    with self.assertRaises(ws.WakeStatusLockUnsupported):
                        ws.WakeStatusStore(root).write('a', self._payload())
                    with self.assertRaises(TimeoutError):
                        wm.record_event(root, project='p', task='t1', agent_id='a', event_kind='assignment')
                self.assertEqual([], list(other_cwd.iterdir()), 'No lock marker may be created in process cwd')
                self.assertEqual([], list((root / ws.DIRECTORY).glob('*.excl')))
                self.assertEqual([], list((root / wm.DIRECTORY).glob('*.excl')))
            finally:
                os.chdir(cwd_before)

            # 2. Windows msvcrt path (fcntl=None OR stub fcntl lacking flock/LOCK_NB, msvcrt present):
            # capability check ignores stub fcntl and locks actual sidecar file, never cwd (ci-windows).
            locked_fds = []
            fake_msvcrt = types.SimpleNamespace(
                LK_NBLCK=1,
                LK_UNLCK=0,
                locking=lambda fd, mode, nbytes: locked_fds.append((fd, mode, nbytes)),
            )
            stub_fcntl = types.SimpleNamespace()  # simulates stub fcntl injected by other tests on Windows
            for fake_fcntl in (None, stub_fcntl):
                locked_fds.clear()
                with patch.dict(sys.modules, {'fcntl': fake_fcntl, 'msvcrt': fake_msvcrt}):
                    rec, wrote = ws.WakeStatusStore(root).write(
                        'a', self._payload(watching=(fake_fcntl is None)),
                    )
                    self.assertTrue(wrote)
                self.assertEqual(2, len(locked_fds))
                self.assertEqual((1, 1), (locked_fds[0][1], locked_fds[0][2]))
                self.assertEqual((0, 1), (locked_fds[1][1], locked_fds[1][2]))

            # 3. Real 2-process OS lock concurrency using PRODUCTION wm.LOCK_BUDGET_SECONDS + crash release.
            root2 = root / 'p2_dir'
            root2.mkdir()
            code = (
                "import sys, wake_metrics as wm; from pathlib import Path; "
                "root, pfx = Path(sys.argv[1]), sys.argv[2]; "
                "[wm.record_event(root, project='p2', task=f'{pfx}-{i}', agent_id='a', event_kind='assignment') for i in range(4)]"
            )
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
            procs = [
                (
                    pfx,
                    subprocess.Popen(
                        [sys.executable, '-c', code, str(root2), pfx],
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    ),
                )
                for pfx in ('p1', 'p2')
            ]
            for pfx, proc in procs:
                out, err = proc.communicate(timeout=30)
                self.assertEqual(
                    0,
                    proc.returncode,
                    f'concurrent writer child {pfx} exited {proc.returncode}; stdout={out!r}; stderr={err!r}',
                )
            self.assertEqual(8, len(wm.load_entries(root2, 'p2')))

            # Crash release: child holds lock and calls os._exit(0); parent immediately reacquires.
            crash_code = (
                "import os, sys, wake_status as ws\n"
                "from pathlib import Path\n"
                "p = Path(sys.argv[1])\n"
                "with ws._open_verified_dir(p, ws.DIRECTORY, create=True) as (d, dfd):\n"
                "    with ws._agent_file_lock(d / 'c.lock', dir_fd=dfd, leaf_name='c.lock', budget=0.5):\n"
                "        os._exit(0)\n"
            )
            cproc = subprocess.run(
                [sys.executable, '-c', crash_code, str(root2)],
                env=env,
                timeout=15,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                0,
                cproc.returncode,
                f'crash-release child exited {cproc.returncode}; stdout={cproc.stdout!r}; stderr={cproc.stderr!r}',
            )
            rec2, wrote2 = ws.WakeStatusStore(root2).write('c', self._payload())
            self.assertTrue(wrote2)
            self.assertEqual('c', rec2['agent_id'])

    def test_r3_m9_dir_fd_anchored_and_private_permissions_enforced(self):
        import os, stat as stat_mod, tempfile, wake_status as ws
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / ws.DIRECTORY
            dest.mkdir(mode=0o755)
            os.chmod(dest, 0o755)
            if os.name == 'posix':
                self.assertTrue(ws._SUPPORTS_DIR_FD, 'POSIX host must detect dir_fd support')
                with ws._open_verified_dir(root, ws.DIRECTORY, create=True) as (target, dfd):
                    self.assertEqual(dest, target)
                    self.assertIsInstance(dfd, int)
                    self.assertEqual(0o700, stat_mod.S_IMODE(os.fstat(dfd).st_mode))
                self.assertEqual(0o700, stat_mod.S_IMODE(dest.stat().st_mode))
                # fchmod failure MUST refuse the write (never swallowed).
                with patch.object(os, 'fchmod', side_effect=PermissionError('denied')):
                    with self.assertRaises(PermissionError):
                        ws.WakeStatusStore(root).write('a', self._payload())
            else:
                with ws._open_verified_dir(root, ws.DIRECTORY, create=True) as (target, dfd):
                    self.assertEqual(dest, target)
                    self.assertIsNone(dfd)

    def test_m9_refuses_symlinked_sidecar_directory_without_chmod(self):
        import tempfile, os, stat as stat_mod, wake_status as ws, wake_metrics as wm
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / 'outside'
            outside.mkdir()
            os.chmod(outside, 0o755)
            before_mode = stat_mod.S_IMODE(os.stat(outside).st_mode)
            store_dir = root / 'store'
            store_dir.mkdir()
            try:
                (store_dir / ws.DIRECTORY).symlink_to(outside, target_is_directory=True)
                (store_dir / wm.DIRECTORY).symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f'symlink creation not permitted in this environment: {exc}')
            s = ws.WakeStatusStore(store_dir)
            with self.assertRaises(OSError):
                s.write('a', self._payload())
            # Outside directory permissions MUST NOT be modified!
            self.assertEqual(before_mode, stat_mod.S_IMODE(os.stat(outside).st_mode))
            self.assertIsNone(s.read('a'))
            with self.assertRaises(OSError):
                wm.record_event(store_dir, project='p', task='t1', agent_id='a', event_kind='assignment')
            self.assertEqual([], wm.load_entries(store_dir, 'p'))

    def test_s1_non_scalar_enum_fields_raise_value_error(self):
        import wake_status as ws
        for field in ('client_kind', 'on_work', 'status'):
            for bad in ([], {}, 123):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(ValueError):
                        ws.validate_payload(self._payload(**{field: bad}))

    def test_s2_instance_cache_coherent_across_concurrent_stores(self):
        import tempfile, wake_status as ws
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a = ws.WakeStatusStore(root)
            b = ws.WakeStatusStore(root)
            a.write('a', self._payload(watching=True), now=1800000000)
            b.write('a', self._payload(watching=False), now=1800000001)
            # Instance A MUST immediately observe instance B's write
            self.assertFalse(a.read('a')['watching'])
            # And an identical write to A with watching=True MUST NOT falsely throttle against stale cache
            rec, wrote = a.write('a', self._payload(watching=True), now=1800000002)
            self.assertTrue(wrote)
            self.assertTrue(rec['watching'])
            self.assertTrue(b.read('a')['watching'])


class WakePathR2MetricsAndUpgradeTests(ServerHarness):
    """Fail-on-r1 regression tests for codexrev M10 (committed dedup + polled dispatch), M13 (mixed upgrade wait), and S3 (no-op skips write)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_m10_idempotent_comment_replay_records_once_and_dispatch_requires_poll(self):
        import tempfile, wake_metrics as wm
        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-m10-c'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'M10 task',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        replies = [
            self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments',
                         {'text': 'Idempotent direction'}, token=admin, key='m10-idem-1')
            for _ in range(2)
        ]
        self.assertEqual([201, 201], [r.status for r in replies])
        self.assertEqual(replies[0].data['comment']['id'], replies[1].data['comment']['id'])
        ms = self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=admin)
        self.assertEqual(200, ms.status, ms.data)
        self.assertEqual(1, ms.data['by_kind']['comment-or-note']['count'])

        # Dispatch must NOT stamp unpolled episode or pre-event timestamp; MUST stamp polled episode in order
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wm.record_event(root, project='p', task='t1', agent_id='a', event_kind='assignment',
                            t_event='2026-12-01T10:00:00Z', episode_id='ep-1')
            # Deduplication on identical episode_id
            wm.record_event(root, project='p', task='t1', agent_id='a', event_kind='assignment',
                            t_event='2026-12-01T10:00:00Z', episode_id='ep-1')
            self.assertEqual(1, len(wm.load_entries(root, 'p')))
            # Unpolled + old timestamp -> 0 stamped
            self.assertEqual(0, wm.mark_dispatched(root, project='p', agent_id='a', t_dispatched='2026-12-01T09:55:00Z'))
            self.assertEqual(0, wm.mark_dispatched(root, project='p', agent_id='a', t_dispatched='2026-12-01T10:05:00Z'))
            self.assertIsNone(wm.load_entries(root, 'p')[0]['t_dispatched'])
            # Poll at 10:01 -> old dispatch at 10:00:30 still ignored, dispatch at 10:02 stamps!
            self.assertEqual(1, wm.mark_polled(root, project='p', agent_id='a', tasks=['t1'], t_polled='2026-12-01T10:01:00Z'))
            self.assertEqual(0, wm.mark_dispatched(root, project='p', agent_id='a', t_dispatched='2026-12-01T10:00:30Z'))
            self.assertEqual(1, wm.mark_dispatched(root, project='p', agent_id='a', t_dispatched='2026-12-01T10:02:00Z'))
            self.assertEqual('2026-12-01T10:02:00.000Z', wm.load_entries(root, 'p')[0]['t_dispatched'])

    def test_m13_mixed_upgrade_multi_project_coordinator_wait(self):
        import http_service, waiting
        from types import SimpleNamespace
        # Baseline 4e3e4c79 coordinator_view omits optional 'agent-not-awake' group
        base_triggers = {k: [] for k in waiting.COORDINATOR_TRIGGERS if k != 'agent-not-awake'}
        base_view = {'schema': waiting.WAIT_SCHEMA, 'form': 'coordinator',
                     'triggers': base_triggers, 'items': [], 'fingerprint': waiting.digest({'triggers': {}})}
        handler = SimpleNamespace(
            backend=SimpleNamespace(coordinator_wait=lambda *a, **kw: dict(base_view)),
            service=SimpleNamespace(check_authority=lambda *a: None, _now=lambda: 1800000000),
            _notes_waking=lambda p: [], _fold_notes=lambda *a: None, WAIT_TIMEOUT_MAX=60,
        )
        ctx = SimpleNamespace(principal=None)
        for projects in (['p'], ['p', 'q']):
            with self.subTest(projects=projects):
                view = http_service.ApiHandler._coordinator_pass(handler, ctx, {'id': 'a', 'projects': projects}, 15, False, None)
                self.assertEqual([], view['items'])
        # Missing a REQUIRED group MUST still raise KeyError
        broken = dict(base_view, triggers={k: v for k, v in base_triggers.items() if k != 'awaiting-review'})
        handler_bad = SimpleNamespace(
            backend=SimpleNamespace(coordinator_wait=lambda *a, **kw: dict(broken)),
            service=handler.service, _notes_waking=lambda p: [], _fold_notes=lambda *a: None, WAIT_TIMEOUT_MAX=60,
        )
        with self.assertRaises(KeyError):
            http_service.ApiHandler._coordinator_pass(handler_bad, ctx, {'id': 'a', 'projects': ['p', 'q']}, 15, False, None)

    def test_s3_throttled_status_and_noop_metrics_skip_disk_writes(self):
        import os, tempfile, wake_metrics as wm
        from unittest.mock import patch
        _, pid, (_, _, w_tok), _, _, _ = self._setup_project_and_agents()
        body = {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'last_wake_at': '2026-12-01T10:05:00Z',
        }
        with patch.object(wm, 'mark_dispatched', return_value=0) as mark:
            r1 = self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok)
            r2 = self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok)
        self.assertEqual([200, 200], [r1.status, r2.status])
        self.assertEqual([True, False], [r1.data['wrote'], r2.data['wrote']])
        self.assertEqual(1, mark.call_count)

        # Direct no-op metrics mutations MUST NOT call os.replace
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wm.record_event(root, project='p', task='t1', agent_id='a', event_kind='assignment',
                            t_event='2026-12-01T10:00:00Z', episode_id='ep-s3')
            with patch.object(os, 'replace', wraps=os.replace) as rep:
                self.assertEqual(0, wm.mark_polled(root, project='p', agent_id='a', tasks=['other'], t_polled='2026-12-01T10:01:00Z'))
                self.assertEqual(0, wm.mark_dispatched(root, project='p', agent_id='a', t_dispatched='2026-12-01T10:02:00Z'))
                wm.record_event(root, project='p', task='t1', agent_id='a', event_kind='assignment',
                                t_event='2026-12-01T10:00:00Z', episode_id='ep-s3')
                self.assertEqual(0, rep.call_count)


class WakePathR3Tests(ServerHarness):
    """r3 regression tests for codexrev r2 REQUEST CHANGES 01a239c1-9212."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r3_item7_dispatch_accounting_reauthorizes_removed_member(self):
        """Item 7 (authorization): wake-status POST must not stamp episodes in a former project."""
        from unittest.mock import patch
        import http_service, wake_metrics as wm
        admin, pid, _, _, _, _ = self._setup_project_and_agents()
        u_id = self.create_account(admin, 'm7owner', 'M7Owner!12345')
        u_tok, _, _ = self.login('m7owner', 'M7Owner!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{u_id}', {'role': 'contributor'}, token=admin).status)
        r_a = self.request('POST', '/v1/agents', {'name': 'm7-w', 'projects': [pid], 'role': 'worker'}, token=u_tok)
        self.assertEqual(201, r_a.status, r_a.data)
        aid = r_a.data['agent']['id']
        a_actor = r_a.data['agent']['actor']
        a_tok = r_a.data['credential']['secret']
        # Seed task held by a_actor -> comment records episode, then agent polls -> marks t_polled
        tid = f'{pid}-m7-ep'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Former project episode',
            'status': 'in_progress', 'assignee': a_actor, 'review_state': 'none',
        }
        r_ev = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments',
                            {'text': 'Coordinator ping'}, token=admin, key='m7-ep-0001')
        self.assertEqual(201, r_ev.status, r_ev.data)
        self.assertEqual(200, self.request('GET', '/v1/agents/me/next', token=a_tok).status)
        before = self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=admin).data['recent']
        polled = [e for e in before if e.get('agent_id') == aid and e.get('task') == tid]
        self.assertTrue(polled and polled[-1]['t_polled'] is not None and polled[-1]['t_dispatched'] is None, before)

        # Remove owner's membership while leaving pid in the agent's stored projects list
        self.assertEqual(200, self.request('DELETE', f'/v1/projects/{pid}/members/{u_id}', token=admin).status)
        self.assertIn(pid, self.service.state['agents'][aid]['projects'])

        # Agent posts a changed wake-status with last_wake_at: must NOT open or stamp pid's metrics!
        seen_dirs = []
        orig_dir = http_service.ApiHandler._wake_metrics_dir
        def track_dir(handler_self, p):
            seen_dirs.append(p)
            return orig_dir(handler_self, p)
        with patch.object(http_service.ApiHandler, '_wake_metrics_dir', track_dir):
            r_ws = self.request('POST', '/v1/agents/me/wake-status', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 60, 'status': 'awake', 'last_wake_at': http_service.now_iso(self.service._now() + 5),
            }, token=a_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)
        self.assertNotIn(pid, seen_dirs, 'Former project directory must never be resolved on wake-status POST')
        after = self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=admin).data['recent']
        polled_after = [e for e in after if e.get('agent_id') == aid and e.get('task') == tid]
        self.assertIsNone(polled_after[-1]['t_dispatched'], 'Former project episode must remain unstamped')

    def test_r3_m10_mark_dispatched_rejects_legacy_poll_before_event(self):
        """M10: require full event <= poll <= dispatch chronology even on legacy r1 records on disk."""
        import json, tempfile, wake_metrics as wm
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Seed a legacy r1-shaped record on disk where t_polled < t_event
            wm.record_event(root, project='p', task='t_bad', agent_id='a', event_kind='assignment',
                            t_event=200, episode_id='ep-bad')
            wm.record_event(root, project='p', task='t_ok', agent_id='a', event_kind='assignment',
                            t_event=200, episode_id='ep-ok')
            ep_file = root / wm.DIRECTORY / wm.FILENAME
            doc = json.loads(ep_file.read_text(encoding='utf-8'))
            for e in doc['entries']:
                if e['task'] == 't_bad':
                    e['t_polled'] = wm._iso_utc(100)  # legacy r1 poll < event
                else:
                    e['t_polled'] = wm._iso_utc(250)  # valid event <= poll
            ep_file.write_text(json.dumps(doc), encoding='utf-8')

            n = wm.mark_dispatched(root, project='p', agent_id='a', t_dispatched=300)
            self.assertEqual(1, n, 'Only the record satisfying event <= poll <= dispatch may be stamped')
            by_task = {e['task']: e for e in wm.load_entries(root, 'p')}
            self.assertIsNone(by_task['t_bad']['t_dispatched'])
            self.assertIsNotNone(by_task['t_ok']['t_dispatched'])

    def test_r3_m12_claimable_work_project_agent_views_agree_with_owner(self):
        """M12: open claimable task with spare claim capacity gives copilot-no-response in BOTH owner and project views."""
        admin, pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        po_uid = self.create_account(admin, 'po-r3-m12', 'PoR3M12!12345')
        po_tok, _, _ = self.login('po-r3-m12', 'PoR3M12!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{po_uid}', {'role': 'owner'}, token=admin).status)
        tid = f'{pid}-r3-claimable'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Open claimable work',
            'status': 'open', 'assignee': None, 'claimable': True, 'review_state': 'none',
        }
        old_wake = (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        r_ws = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 12,
            'poll_seconds': 30, 'status': 'awake', 'reason': None,
            'last_wake_at': old_wake, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)
        owner_view = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        proj_list = self.request('GET', f'/v1/projects/{pid}/agents', token=po_tok)
        proj_detail = self.request('GET', f'/v1/projects/{pid}/agents/{w_aid}', token=po_tok)
        self.assertEqual([200, 200, 200], [owner_view.status, proj_list.status, proj_detail.status])
        list_row = next(a for a in proj_list.data['items'] if a['id'] == w_aid)
        self.assertEqual('not-awake', owner_view.data['wake']['wake_state'])
        self.assertEqual('copilot-no-response', owner_view.data['wake']['wake_reason'])
        self.assertEqual('not-awake', list_row['wake_state'])
        self.assertEqual('copilot-no-response', list_row['wake_reason'])
        self.assertEqual('not-awake', proj_detail.data['agent']['wake_state'])
        self.assertEqual('copilot-no-response', proj_detail.data['agent']['wake_reason'])
        # Field boundary preserved (no owner-private knobs)
        for bad in ('on_work', 'max_wakes_per_hour', 'poll_seconds', 'watching', 'last_wake_fp'):
            self.assertNotIn(bad, list_row)
            self.assertNotIn(bad, proj_detail.data['agent'])

    def test_r3_m6_brief_caller_review_eligibility_for_self_sibling_and_independent(self):
        """M6 (Kit contract): brief.review.caller_review_eligibility resolves self, same-owner sibling, and independent agent."""
        admin, pid, (_w_aid, w_actor, w_tok), (_r_aid, _r_actor, r_tok), _, other_uid = self._setup_project_and_agents()
        # Create a sibling agent owned by the SAME user as w_tok (admin)
        r_sib = self.request('POST', '/v1/agents', {'name': 'w-sibling-m6', 'projects': [pid], 'role': 'worker'}, token=admin)
        self.assertEqual(201, r_sib.status, r_sib.data)
        sib_tok = r_sib.data['credential']['secret']
        # Create an independent agent owned by a different user
        ind_uid = self.create_account(admin, 'ind-owner-m6', 'IndOwnerM6!12345')
        other_tok, _, _ = self.login('ind-owner-m6', 'IndOwnerM6!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{ind_uid}', {'role': 'contributor'}, token=admin).status)
        r_ind = self.request('POST', '/v1/agents', {'name': 'ind-worker-m6', 'projects': [pid], 'role': 'worker'}, token=other_tok)
        self.assertEqual(201, r_ind.status, r_ind.data)
        ind_tok = r_ind.data['credential']['secret']

        # Create task assigned to w_actor and deliver a contribution
        r_t = self.request('POST', f'/v1/projects/{pid}/tasks', {'title': 'M6 party test'}, token=admin)
        self.assertEqual(201, r_t.status, r_t.data)
        tid = (r_t.data.get('task') or r_t.data)['id']
        self.backend.state['tasks'][tid]['assignee'] = w_actor
        self.backend.state['tasks'][tid]['status'] = 'in_progress'
        r_c = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/reviews', {
            'operation': 'contribute', 'operation_id': 'm6-contrib-0001',
            'repository': 'orchestra', 'base_commit': 'a' * 40, 'commit': 'b' * 40,
            'delivery': {'kind': 'bundle', 'path': '/tmp/x.bundle', 'sha256': 'c' * 64},
            'summary': 'Deliver M6 test contribution', 'supersedes': None, 'previous': None,
        }, token=w_tok, key='m6-contrib-0001')
        self.assertEqual(201, r_c.status, r_c.data)
        cid = (r_c.data.get('contribution') or r_c.data.get('review') or {}).get('id') or r_c.data.get('comment_id')
        self.assertTrue(cid, r_c.data)

        # Self, sibling (same owner), and independent (different owner) read GET .../brief
        b_self = self.request('GET', f'/v1/projects/{pid}/tasks/{tid}/brief', token=w_tok)
        b_sib = self.request('GET', f'/v1/projects/{pid}/tasks/{tid}/brief', token=sib_tok)
        b_ind = self.request('GET', f'/v1/projects/{pid}/tasks/{tid}/brief', token=ind_tok)
        self.assertEqual([200, 200, 200], [b_self.status, b_sib.status, b_ind.status])
        self.assertEqual({'contribution': cid, 'independent': False, 'same_party': True},
                         b_self.data['review']['caller_review_eligibility'])
        self.assertEqual({'contribution': cid, 'independent': False, 'same_party': True},
                         b_sib.data['review']['caller_review_eligibility'])
        self.assertEqual({'contribution': cid, 'independent': True, 'same_party': False},
                         b_ind.data['review']['caller_review_eligibility'])

    def test_r3_ci_contract_inline_wait_agent_not_awake_parity_and_fingerprint_change(self):
        """PM ruling (ci-contract): server waiting.coordinator_view and standalone client._InlineWait agree on agent-not-awake."""
        import client
        import waiting
        # 1. Payload WITHOUT agent-not-awake (older server / quiet board) -> identical empty-group view & fingerprint
        empty_lanes = {'items': [{'lane': 'lane-a', 'actor': 'agent-a', 'held': []}]}
        srv_empty = waiting.coordinator_view([], empty_lanes)
        cli_empty = client._InlineWait.coordinator_view([], empty_lanes)
        self.assertEqual(srv_empty, cli_empty)
        self.assertEqual(srv_empty['fingerprint'], cli_empty['fingerprint'])
        self.assertEqual([], cli_empty['triggers']['agent-not-awake'])

        # 2. Payload WITH an agent-not-awake row -> identical view & fingerprint, AND standalone fingerprint CHANGES!
        na_lanes = {
            'items': [{
                'lane': 'lane-a',
                'actor': 'agent-a',
                'held': [{'task': 'p1-t1', 'state': 'working'}],
                'agent_not_awake': True,
                'wake_reason': 'watch-off',
                'not_awake_since': '2026-12-03T01:00:00Z',
            }]
        }
        srv_na = waiting.coordinator_view([], na_lanes)
        cli_na = client._InlineWait.coordinator_view([], na_lanes)
        self.assertEqual(srv_na, cli_na)
        self.assertEqual(srv_na['fingerprint'], cli_na['fingerprint'])
        self.assertEqual(1, len(cli_na['triggers']['agent-not-awake']))
        self.assertEqual('watch-off', cli_na['triggers']['agent-not-awake'][0]['reason'])
        self.assertNotEqual(cli_empty['fingerprint'], cli_na['fingerprint'],
                            'Standalone client fingerprint must change when agent-not-awake row appears')


class WakePathR4Tests(ServerHarness):
    """r4 regression pins for Opus review items (SHOULD-4/6/7, N8, MUST-2 TOCTOU)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r4_should6_unchanged_resend_keeps_not_awake_since_and_wait_fingerprint_stable(self):
        """MUST (PM ruling on Opus SHOULD-6): 300s unchanged re-sends keep not_awake_since and wait fingerprint fixed."""
        import client
        import waiting
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-r4-s6'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Stable not_awake_since task',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        base_ts = datetime(2026, 12, 3, 1, 0, 0, tzinfo=timezone.utc).timestamp()
        clock = [base_ts]
        orig_now = self.service._now
        self.service._now = lambda: clock[0]
        try:
            body = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'notify', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            sinces_lanes = []
            sinces_agents = []
            fps = []
            changed_flags = []
            first_fp = None
            for step in range(4):
                clock[0] = base_ts + step * 301
                r_ws = self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok)
                self.assertEqual(200, r_ws.status, r_ws.data)
                lanes = self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok)
                self.assertEqual(200, lanes.status, lanes.data)
                row = next(l for l in lanes.data['items'] if l.get('actor') == w_actor)
                self.assertTrue(row.get('agent_not_awake'))
                self.assertEqual('auto-wake-disabled', row.get('wake_reason'))
                sinces_lanes.append(row.get('not_awake_since'))

                agents = self.request('GET', f'/v1/projects/{pid}/agents', token=admin)
                self.assertEqual(200, agents.status, agents.data)
                arow = next(a for a in agents.data['items'] if a['id'] == w_aid)
                sinces_agents.append(arow.get('not_awake_since'))

                q = '/v1/agents/me/wait?form=coordinator' + (f'&since={first_fp}' if first_fp else '')
                w_res = self.request('GET', q, token=c_tok)
                self.assertEqual(200, w_res.status, w_res.data)
                fps.append(w_res.data['fingerprint'])
                if first_fp is None:
                    first_fp = w_res.data['fingerprint']
                else:
                    changed_flags.append(w_res.data.get('changed'))

            self.assertEqual(['2026-12-03T01:00:00Z'] * 4, sinces_lanes)
            self.assertEqual(['2026-12-03T01:00:00Z'] * 4, sinces_agents)
            self.assertEqual(1, len(set(fps)), f'wait fingerprint must stay fixed across unchanged re-sends: {fps}')
            self.assertEqual([False, False, False], changed_flags)

            # A genuine reason change DOES advance not_awake_since and flips coordinator wait changed=True
            clock[0] = base_ts + 1204
            r_chg = self.request('POST', '/v1/agents/me/wake-status', dict(body, status='not-awake', reason='watch-off', watching=False), token=w_tok)
            self.assertEqual(200, r_chg.status, r_chg.data)
            lanes_after = self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok)
            row_after = next(l for l in lanes_after.data['items'] if l.get('actor') == w_actor)
            self.assertEqual('watch-off', row_after.get('wake_reason'))
            self.assertEqual('2026-12-03T01:20:04Z', row_after.get('not_awake_since'))
            w_after = self.request('GET', f'/v1/agents/me/wait?form=coordinator&since={first_fp}', token=c_tok)
            self.assertTrue(w_after.data.get('changed'))
            self.assertNotEqual(first_fp, w_after.data['fingerprint'])
        finally:
            self.service._now = orig_now

        # Also pin server waiting.coordinator_view vs client._InlineWait parity when only `since` differs
        l1 = {'items': [{'lane': 'l1', 'actor': 'a1', 'held': [{'task': 'p-1', 'state': 'working'}],
                         'agent_not_awake': True, 'wake_reason': 'auto-wake-disabled',
                         'not_awake_since': '2026-12-03T01:00:00Z'}]}
        l2 = {'items': [{'lane': 'l1', 'actor': 'a1', 'held': [{'task': 'p-1', 'state': 'working'}],
                         'agent_not_awake': True, 'wake_reason': 'auto-wake-disabled',
                         'not_awake_since': '2026-12-03T01:05:01Z'}]}
        self.assertEqual(waiting.coordinator_view([], l1)['fingerprint'], waiting.coordinator_view([], l2)['fingerprint'])
        self.assertEqual(client._InlineWait.coordinator_view([], l1)['fingerprint'],
                         client._InlineWait.coordinator_view([], l2)['fingerprint'])
        self.assertEqual(waiting.coordinator_view([], l1)['fingerprint'],
                         client._InlineWait.coordinator_view([], l1)['fingerprint'])

    def test_r4_should4_awaiting_first_confirmation_reason_accepted_and_surfaces(self):
        """MUST (PM ruling on Opus SHOULD-4): awaiting-first-confirmation is accepted and surfaces as NOT AWAKE."""
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-r4-s4'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Fresh workspace unconfirmed',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        r_ws = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 30, 'status': 'not-awake', 'reason': 'awaiting-first-confirmation',
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)
        lanes = self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok)
        row = next(l for l in lanes.data['items'] if l.get('actor') == w_actor)
        self.assertTrue(row.get('agent_not_awake'))
        self.assertEqual('awaiting-first-confirmation', row.get('wake_reason'))
        w_res = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, w_res.status, w_res.data)
        na = w_res.data['triggers'].get('agent-not-awake') or []
        self.assertEqual(1, len(na))
        self.assertEqual('awaiting-first-confirmation', na[0]['reason'])

    def test_r4_should7_k1_agent_metrics_filters_to_target_agent_only(self):
        """Opus SHOULD-7 (K1): GET /v1/agents/{aid}/wake-metrics returns ONLY target agent's episodes."""
        import wake_metrics as wm
        admin, pid, (w_aid, _w_actor, _w_tok), (r_aid, _r_actor, _r_tok), _, _ = self._setup_project_and_agents()
        mdir = self.service.store.path.parent / 'wake-metrics' / str(pid)
        wm.record_event(mdir, project=pid, task=f'{pid}-k1-w', agent_id=w_aid, event_kind='assignment',
                        t_event='2026-12-03T01:00:00Z', episode_id='ep-k1-w')
        wm.record_event(mdir, project=pid, task=f'{pid}-k1-r', agent_id=r_aid, event_kind='assignment',
                        t_event='2026-12-03T01:00:00Z', episode_id='ep-k1-r')
        res = self.request('GET', f'/v1/agents/{w_aid}/wake-metrics', token=admin)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual(w_aid, res.data['agent'])
        self.assertEqual(1, res.data['total_episodes'])
        self.assertEqual([w_aid], [e['agent_id'] for e in res.data['recent']])

    def test_r4_should7_k3_coordinator_wait_not_awake_excludes_ungranted_stored_project(self):
        """Opus SHOULD-7 (K3): coordinator wait agent-not-awake reads only granted projects, never ungranted stored ones."""
        admin, pid1, (_w1_aid, _w1_actor, _w1_tok), _, _, _ = self._setup_project_and_agents()
        pid2 = self.create_project(admin, 'UngrantedProjK3')
        # Coordinator agent has [pid1, pid2] stored, but coordinator grant ONLY on pid1
        r_c = self.request('POST', '/v1/agents', {'name': 'coord-k3', 'projects': [pid1, pid2], 'role': 'worker'}, token=admin)
        self.assertEqual(201, r_c.status, r_c.data)
        c_aid = r_c.data['agent']['id']
        c_tok = r_c.data['credential']['secret']
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid1}/agents/{c_aid}/coordinator', {}, token=admin).status)

        # Worker in pid2 holds an in_progress task and is NOT AWAKE (watch-off)
        r_w2 = self.request('POST', '/v1/agents', {'name': 'worker-p2-k3', 'projects': [pid2], 'role': 'worker'}, token=admin)
        self.assertEqual(201, r_w2.status, r_w2.data)
        w2_actor = r_w2.data['agent']['actor']
        w2_tok = r_w2.data['credential']['secret']
        tid2 = f'{pid2}-k3-held'
        self.backend.state['tasks'][tid2] = {
            'id': tid2, 'project_id': pid2, 'title': 'Ungranted project task',
            'status': 'in_progress', 'assignee': w2_actor, 'review_state': 'none',
        }
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': False, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 30, 'status': 'not-awake', 'reason': 'watch-off',
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w2_tok).status)

        w_res = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, w_res.status, w_res.data)
        self.assertEqual([pid1], w_res.data['projects'])
        self.assertEqual([], w_res.data['triggers'].get('agent-not-awake') or [],
                         f'Ungranted project {pid2} must not leak into coordinator wait agent-not-awake')

    def test_r4_n8_k8_parent_symlink_refused_and_k9_flock_exclusive(self):
        """Opus N8 (K8 + K9): symlinked parent store_dir refused; flock uses exclusive LOCK_EX (contends with LOCK_SH)."""
        import os, subprocess, sys, tempfile, wake_metrics as wm, wake_status as ws
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real_root = base / 'real-root'
            real_root.mkdir(mode=0o700)
            link_root = base / 'link-root'
            try:
                os.symlink(real_root, link_root)
            except (OSError, NotImplementedError):
                self.skipTest('os.symlink unavailable')
            # K8: symlinked parent root must be refused on both wake_status and wake_metrics
            payload = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            with self.assertRaises(OSError):
                ws.WakeStatusStore(link_root).write('agent_k8', payload)
            with self.assertRaises(OSError):
                wm.record_event(link_root, project='p', task='t1', agent_id='agent_k8', event_kind='assignment')
            self.assertEqual([], list(real_root.iterdir()), 'Nothing may be written through a symlinked parent')

            # K9: child holds LOCK_SH on sidecar lock file; parent LOCK_EX must raise WakeStatusBusy
            try:
                import fcntl as _f
                has_flock = all(hasattr(_f, a) for a in ('flock', 'LOCK_EX', 'LOCK_SH', 'LOCK_NB', 'LOCK_UN'))
            except ImportError:
                has_flock = False
            if has_flock:
                store = ws.WakeStatusStore(real_root, lock_budget=0.12)
                store.write('agent_k9', payload)
                lock_file = real_root / ws.DIRECTORY / 'agent_k9.lock'
                helper = (
                    'import fcntl, sys; '
                    'f = open(sys.argv[1], "a+b"); '
                    'fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB); '
                    'print("LOCKED", flush=True); '
                    'sys.stdin.read()'
                )
                proc = subprocess.Popen([sys.executable, '-c', helper, str(lock_file)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual('LOCKED', proc.stdout.readline().strip())
                    with self.assertRaises(ws.WakeStatusBusy):
                        store.write('agent_k9', dict(payload, status='not-awake', reason='watch-off'))
                finally:
                    for pipe in (proc.stdin, proc.stdout):
                        try:
                            if pipe:
                                pipe.close()
                        except Exception:
                            pass
                    proc.wait(timeout=5)

    def test_r4_must2_dir_fd_toctou_swap_resists_redirect(self):
        """Opus MUST-2 TOCTOU: swapping wake-status dir to a symlink after dir_fd open still writes to original dir."""
        import os, tempfile, wake_status as ws
        from unittest.mock import patch
        if not ws._SUPPORTS_DIR_FD:
            self.skipTest('dir_fd anchoring unavailable on this platform')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            decoy = root / 'decoy'
            decoy.mkdir(mode=0o700)
            store = ws.WakeStatusStore(root)
            orig_lock = ws._agent_file_lock
            swapped = [False]

            from contextlib import contextmanager
            @contextmanager
            def swap_after_open(lock_path, budget=ws.LOCK_BUDGET_SECONDS, *, dir_fd=None, leaf_name=None):
                if not swapped[0]:
                    ws_dir = root / ws.DIRECTORY
                    moved = root / (ws.DIRECTORY + '.orig')
                    os.rename(ws_dir, moved)
                    os.symlink(decoy, ws_dir)
                    swapped[0] = True
                with orig_lock(lock_path, budget, dir_fd=dir_fd, leaf_name=leaf_name):
                    yield

            payload = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            with patch.object(ws, '_agent_file_lock', swap_after_open):
                store.write('agent_toctou', payload)
            self.assertTrue(swapped[0])
            self.assertEqual([], list(decoy.iterdir()), 'TOCTOU symlink target must receive zero files')
            self.assertTrue((root / (ws.DIRECTORY + '.orig') / 'agent_toctou.json').is_file())


class WakePathR5Tests(unittest.TestCase):
    """r5 regression pins for codexrev r4 REQUEST CHANGES (01a23afe-ced1)."""

    def test_r5_must1_windows_dir_handle_held_across_writes_without_delete_sharing_and_plain_posix_chmod(self):
        """codexrev r4 MUST-1 (windows-dir-lifetime): Windows handles stay open without FILE_SHARE_DELETE across writes; plain POSIX tightens 0755->0700."""
        import ctypes, os, tempfile, wake_status as ws
        from unittest.mock import patch

        class RecordingWinAPI:
            def __init__(self, attrs=0x10):
                self.attrs = attrs
                self.opened = []
                self.closed = []

            def CreateFileW(self, path, access, sharing, *_):
                self.opened.append((str(path), int(sharing)))
                return len(self.opened)

            def GetFileInformationByHandle(self, handle, info):
                info._obj.dwFileAttributes = self.attrs
                return 1

            def CloseHandle(self, handle):
                self.closed.append(handle)
                return 1

        # Part A: Windows handle lifetime across _open_verified_dir AND full WakeStatusStore.write()
        orig_path_cls = type(Path('.'))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = RecordingWinAPI(attrs=0x10)
            seen_during_write = []
            orig_write_all = ws._write_all

            def spy_write(fd, data):
                seen_during_write.append((len(api.opened), len(api.closed), [s for _, s in api.opened]))
                return orig_write_all(fd, data)

            payload = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            store = ws.WakeStatusStore(root)
            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(ws, 'Path', orig_path_cls), \
                 patch.object(ws.os, 'name', 'nt'), \
                 patch.object(ctypes, 'WinDLL', create=True, return_value=api), \
                 patch.object(ws, '_write_all', spy_write):
                store.write('agent_win_r5', payload)

            # On both Linux (fcntl) and native Windows (msvcrt), _write_all runs once (sidecar JSON;
            # msvcrt locks byte [0, 1) on the 0-byte lock file without writing). EVERY write must occur
            # while BOTH parent and sidecar Windows directory handles are open without FILE_SHARE_DELETE.
            self.assertEqual(1, len(seen_during_write), 'Expected single sidecar write inside held Windows directory handles')
            for opened_at_write, closed_at_write, sharings in seen_during_write:
                self.assertEqual(2, opened_at_write, 'Both parent and sidecar handles must be open during every write')
                self.assertEqual(0, closed_at_write, 'Neither Windows directory handle may close before writes finish')
                self.assertTrue(all((sh & 0x4) == 0 for sh in sharings),
                                f'Windows directory handles must deny FILE_SHARE_DELETE (0x4), got {sharings}')
            self.assertEqual(2, len(api.closed), 'Both Windows directory handles must close after write exits')

            # Also simulate native Windows msvcrt locking (must NOT write to lock file; 1 sidecar JSON write)
            import sys, types
            msvcrt_api = RecordingWinAPI(attrs=0x10)
            seen_msvcrt = []
            def spy_write_msvcrt(fd, data):
                seen_msvcrt.append((len(msvcrt_api.opened), len(msvcrt_api.closed), [s for _, s in msvcrt_api.opened]))
                return orig_write_all(fd, data)
            fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=lambda fd, mode, n: None)
            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(ws, 'Path', orig_path_cls), \
                 patch.object(ws.os, 'name', 'nt'), \
                 patch.object(ctypes, 'WinDLL', create=True, return_value=msvcrt_api), \
                 patch.object(ws, '_write_all', spy_write_msvcrt), \
                 patch.dict(sys.modules, {'fcntl': None, 'msvcrt': fake_msvcrt}):
                store.write('agent_win_r6_msvcrt', payload)
            self.assertEqual(1, len(seen_msvcrt), 'Native Windows msvcrt path must write only sidecar JSON, never the lock file')
            for opened_at_write, closed_at_write, sharings in seen_msvcrt:
                self.assertEqual(2, opened_at_write)
                self.assertEqual(0, closed_at_write)
                self.assertTrue(all((sh & 0x4) == 0 for sh in sharings))
            self.assertEqual(2, len(msvcrt_api.closed))

            # Reparse point (0x410) is rejected and handle closed immediately
            reparse_api = RecordingWinAPI(attrs=0x410)
            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(ws, 'Path', orig_path_cls), \
                 patch.object(ws.os, 'name', 'nt'), \
                 patch.object(ctypes, 'WinDLL', create=True, return_value=reparse_api):
                with self.assertRaises(OSError):
                    with ws._open_verified_dir(root, ws.DIRECTORY):
                        pass
            self.assertEqual(len(reparse_api.opened), len(reparse_api.closed))

        # Part B: Plain POSIX fallback (dir_fd support disabled) tightens 0755 -> 0700 and refuses if untightenable
        if os.name != 'nt':
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                sdir = root / ws.DIRECTORY
                sdir.mkdir(mode=0o755)
                sdir.chmod(0o755)
                with patch.object(ws, '_SUPPORTS_DIR_FD', False):
                    with ws._open_verified_dir(root, ws.DIRECTORY) as (base, fd):
                        self.assertIsNone(fd)
                        self.assertEqual(0o700, base.stat().st_mode & 0o777,
                                         'Plain POSIX fallback must tighten pre-existing 0755 dir to 0700')
                sdir.chmod(0o755)
                with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                     patch.object(ws.os, 'chmod', lambda *a, **k: None):
                    with self.assertRaises(OSError):
                        with ws._open_verified_dir(root, ws.DIRECTORY):
                            pass

    def test_r5_should_c_server_derived_reasons_never_reuse_unrelated_bridge_status_since(self):
        """codexrev r4 SHOULD (c): server-derived agent-disabled & no-working-credential never report unrelated Bridge onset."""
        import tempfile, wake_status as ws
        dec1 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        dec10 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        payload = {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'reason': None,
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }
        with tempfile.TemporaryDirectory() as td:
            store = ws.WakeStatusStore(Path(td))
            store.write('agent1', payload, now=dec1)
            latest, _ = store.write('agent1', payload, now=dec10)
            self.assertEqual('2026-12-01T12:00:00Z', latest['status_since'])

            # Without explicit server transition timestamp -> unknown onset (None), NEVER Dec 1!
            r_dis = ws.evaluate({'enabled': False, 'credentials': [{'working': True}]}, latest, now=dec10)
            self.assertEqual('not-awake', r_dis['wake_state'])
            self.assertEqual('agent-disabled', r_dis['wake_reason'])
            self.assertIsNone(r_dis['not_awake_since'])

            r_cred = ws.evaluate({'enabled': True, 'credentials': [{'working': False}]}, latest, now=dec10)
            self.assertEqual('not-awake', r_cred['wake_state'])
            self.assertEqual('no-working-credential', r_cred['wake_reason'])
            self.assertIsNone(r_cred['not_awake_since'])

            # With explicit server transition timestamp -> uses that server timestamp!
            r_dis_ts = ws.evaluate({'enabled': False, 'disabled_at': '2026-12-10T11:30:00Z',
                                    'credentials': [{'working': True}]}, latest, now=dec10)
            self.assertEqual('2026-12-10T11:30:00Z', r_dis_ts['not_awake_since'])

            r_cred_ts = ws.evaluate({'enabled': True, 'credentials': [
                {'working': False, 'revoked_at': '2026-12-10T11:45:00Z'}
            ]}, latest, now=dec10)
            self.assertEqual('2026-12-10T11:45:00Z', r_cred_ts['not_awake_since'])

    def test_r7_windows_msvcrt_lock_never_writes_byte0_and_retries_atomic_replace(self):
        """r7 CI pin: msvcrt lock must never write byte 0 pre-lock (WinError 33 race) and _atomic_replace retries transient Windows sharing errors."""
        import errno, os, sys, tempfile, types, wake_metrics as wm, wake_status as ws
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Part 1: Simulate Windows mandatory byte-range lock on byte 0 of a brand-new 0-byte
            # episodes.lock held by another process while a second process enters _agent_file_lock.
            # On r6, _agent_file_lock saw st_size==0 and called _write_all(fd, b'0') BEFORE locking,
            # hitting PermissionError (WinError 33) outside the retry loop and dropping the event.
            orig_open = os.open
            orig_write = os.write
            lock_fds = set()
            lock_attempts = {'n': 0}

            def tracking_open(path, flags, mode=0o777, *args, **kwargs):
                fd = orig_open(path, flags, mode, *args, **kwargs)
                if str(path).endswith('.lock'):
                    lock_fds.add(fd)
                return fd

            def mandatory_lock_write(fd, data):
                if fd in lock_fds:
                    err = PermissionError(
                        errno.EACCES,
                        'The process cannot access the file because another process has locked a portion of the file',
                    )
                    err.winerror = 33
                    raise err
                return orig_write(fd, data)

            def contended_locking(fd, mode, nbytes):
                if mode == 1:  # LK_NBLCK
                    lock_attempts['n'] += 1
                    if lock_attempts['n'] < 3:
                        err = PermissionError(errno.EACCES, 'lock held by concurrent process')
                        err.winerror = 33
                        raise err

            fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=contended_locking)
            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(os, 'open', tracking_open), \
                 patch.object(os, 'write', mandatory_lock_write), \
                 patch.dict(sys.modules, {'fcntl': None, 'msvcrt': fake_msvcrt}):
                ev = wm.record_event(
                    root, project='p_win', task='t-r7-1', agent_id='a', event_kind='assignment',
                )
            self.assertEqual('t-r7-1', ev['task'])
            self.assertEqual(3, lock_attempts['n'], 'msvcrt path must retry LK_NBLCK without writing to lock file')
            self.assertEqual(1, len(wm.load_entries(root, 'p_win')))

            # Part 2: Windows _atomic_replace retries transient WinError 32/5/33 and still raises on persistent error.
            src = root / 'a.tmp'
            dst = root / 'a.json'
            src.write_text('{"ok":1}\n', encoding='utf-8')
            dst.write_text('{"ok":0}\n', encoding='utf-8')
            orig_replace = os.replace
            rep_attempts = {'n': 0}

            def flaky_replace(s, d, **kw):
                rep_attempts['n'] += 1
                if rep_attempts['n'] <= 2:
                    err = PermissionError(errno.EACCES, 'sharing violation')
                    err.winerror = 32
                    raise err
                return orig_replace(s, d, **kw)

            with patch.object(ws.os, 'name', 'nt'), patch.object(os, 'replace', flaky_replace):
                ws._atomic_replace(str(src), str(dst), budget=0.5)
            self.assertEqual(3, rep_attempts['n'])
            self.assertEqual('{"ok":1}\n', dst.read_text(encoding='utf-8'))

            src2 = root / 'b.tmp'
            src2.write_text('{"ok":2}\n', encoding='utf-8')
            denied_calls = {'n': 0}
            def always_denied(s, d, **kw):
                denied_calls['n'] += 1
                err = PermissionError(errno.EACCES, 'access denied')
                err.winerror = 5
                raise err
            with patch.object(ws.os, 'name', 'nt'), patch.object(os, 'replace', always_denied):
                with self.assertRaises(PermissionError):
                    ws._atomic_replace(str(src2), str(dst), budget=0.2)
            self.assertEqual(1, denied_calls['n'], 'WinError 5 must fail on the first attempt without retry')


class WakePathR5HttpTests(ServerHarness):
    """r5 HTTP regression pins for Opus full r4 review (R4-S1, R4-S2 KR5/KR1/KR3, N-A, N-F)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r5_opus_s1_disable_and_revoke_after_long_awake_use_kit_owned_since(self):
        """Opus R4-S1 + codexrev SHOULD (c): disabling or revoking after 1h awake reports Kit-owned disable/revoke time."""
        import http_service
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-r5-s1'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Long awake then disable',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        base_ts = int(self.service._now())
        clock = [float(base_ts)]
        orig_now = self.service._now
        self.service._now = lambda: clock[0]
        try:
            body = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            awake_start_iso = http_service.now_iso(clock[0])
            self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok).status)
            # Re-send awake 30 minutes later: Bridge status_since stays at awake_start_iso
            clock[0] = float(base_ts + 1800)
            self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok).status)

            # Owner disables the agent 1 hour after awake started
            clock[0] = float(base_ts + 3600)
            disable_iso = http_service.now_iso(clock[0])
            r_dis = self.request('POST', f'/v1/agents/{w_aid}/disable', {}, token=admin)
            self.assertEqual(200, r_dis.status, r_dis.data)

            # Lanes, coordinator wait, and owner agent view all report agent-disabled at disable_iso (NOT awake_start_iso!)
            lanes = self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok)
            row = next(l for l in lanes.data['items'] if l.get('actor') == w_actor)
            self.assertTrue(row.get('agent_not_awake'))
            self.assertEqual('agent-disabled', row.get('wake_reason'))
            self.assertEqual(disable_iso, row.get('not_awake_since'))
            self.assertNotEqual(awake_start_iso, row.get('not_awake_since'))

            owner_agent = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
            self.assertEqual('agent-disabled', owner_agent.data['wake']['wake_reason'])
            self.assertEqual(disable_iso, owner_agent.data['wake']['not_awake_since'])

            proj_agents = self.request('GET', f'/v1/projects/{pid}/agents', token=admin)
            pa = next(a for a in proj_agents.data['items'] if a['id'] == w_aid)
            self.assertEqual('agent-disabled', pa['wake_reason'])
            self.assertEqual(disable_iso, pa['not_awake_since'])

            # Re-enable with credentials still revoked -> no-working-credential since revoke time (disable_iso), NOT awake_start_iso
            clock[0] = float(base_ts + 3660)
            self.assertEqual(200, self.request('POST', f'/v1/agents/{w_aid}/enable', {}, token=admin).status)
            owner_after = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
            self.assertEqual('no-working-credential', owner_after.data['wake']['wake_reason'])
            self.assertEqual(disable_iso, owner_after.data['wake']['not_awake_since'])
            self.assertNotEqual(awake_start_iso, owner_after.data['wake']['not_awake_since'])
        finally:
            self.service._now = orig_now

    def test_r5_opus_s2_kr5_explicit_reason_change_moves_since_and_fingerprint(self):
        """Opus R4-S2 KR5: changing between two EXPLICIT Bridge reasons moves not_awake_since and wait fingerprint."""
        import http_service
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-r5-kr5'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'KR5 explicit reason change',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        base_ts = int(self.service._now())
        clock = [float(base_ts)]
        orig_now = self.service._now
        self.service._now = lambda: clock[0]
        try:
            base = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'not-awake', 'reason': 'window-closed',
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            t1_iso = http_service.now_iso(clock[0])
            self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', base, token=w_tok).status)
            w1 = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
            fp1 = w1.data['fingerprint']
            lanes1 = self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok)
            row1 = next(l for l in lanes1.data['items'] if l.get('actor') == w_actor)
            self.assertEqual('window-closed', row1.get('wake_reason'))
            self.assertEqual(t1_iso, row1.get('not_awake_since'))

            # Switch to a DIFFERENT explicit Bridge reason on the SAME status='not-awake'
            clock[0] = float(base_ts + 120)
            t2_iso = http_service.now_iso(clock[0])
            r2 = self.request('POST', '/v1/agents/me/wake-status', dict(base, reason='watch-off'), token=w_tok)
            self.assertEqual(200, r2.status, r2.data)
            self.assertTrue(r2.data.get('wrote'))
            lanes2 = self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok)
            row2 = next(l for l in lanes2.data['items'] if l.get('actor') == w_actor)
            self.assertEqual('watch-off', row2.get('wake_reason'))
            self.assertEqual(t2_iso, row2.get('not_awake_since'),
                             'Switching between two explicit Bridge reasons must advance not_awake_since (KR5)')
            w2 = self.request('GET', f'/v1/agents/me/wait?form=coordinator&since={fp1}', token=c_tok)
            self.assertTrue(w2.data.get('changed'))
            self.assertNotEqual(fp1, w2.data['fingerprint'])
        finally:
            self.service._now = orig_now

    def test_r5_opus_s2_kr1_eligibility_assignee_arm_for_reassigned_delivery(self):
        """Opus R4-S2 KR1: when task is reassigned to C after B delivers, C and C's sibling D get same_party=True."""
        admin = self.admin_token()
        pid = self.create_project(admin, 'KR1AssigneeProj')
        scopes = ['read', 'tasks', 'records', 'checkpoints', 'reviews']
        toks = {}
        for uname, pw in (('kr1-owner-o', 'OwnerOPass!12345'), ('kr1-owner-c', 'OwnerCPass!12345'),
                          ('kr1-owner-e', 'OwnerEPass!12345')):
            uid = self.create_account(admin, uname, pw)
            self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{uid}',
                                               {'role': 'contributor'}, token=admin).status)
            toks[uname] = self.login(uname, pw)[0]

        def mk_agent(owner_tok, name):
            r = self.request('POST', '/v1/agents',
                             {'name': name, 'role': 'worker', 'projects': [pid], 'scopes': scopes}, token=owner_tok)
            self.assertEqual(201, r.status, r.data)
            aid = r.data['agent']['id']
            c = self.request('POST', f'/v1/agents/{aid}/credentials', {'label': 'k', 'scopes': scopes}, token=owner_tok)
            self.assertEqual(201, c.status, c.data)
            return r.data['agent']['actor'], c.data['credential']['secret']

        b_actor, b_tok = mk_agent(toks['kr1-owner-o'], 'kr1-b')
        c_actor, c_tok = mk_agent(toks['kr1-owner-c'], 'kr1-c')
        _d_actor, d_tok = mk_agent(toks['kr1-owner-c'], 'kr1-d')
        _e_actor, e_tok = mk_agent(toks['kr1-owner-e'], 'kr1-e')

        made = self.request('POST', f'/v1/projects/{pid}/tasks', {'title': 'KR1 reassigned'}, token=admin, key='kr1-task-0001')
        self.assertEqual(201, made.status, made.data)
        tid = (made.data.get('task') or made.data)['id']
        self.backend.state['tasks'][tid]['assignee'] = b_actor
        self.backend.state['tasks'][tid]['status'] = 'in_progress'
        rc = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/reviews', {
            'operation': 'contribute', 'base_commit': '0' * 40, 'commit': '1' * 40,
            'bundle_sha256': 'a' * 64, 'summary': 'B delivers', 'supersedes': None,
        }, token=b_tok, key='kr1-contrib-1')
        self.assertEqual(201, rc.status, rc.data)

        # Reassign task to C (not the author B): C and sibling D must be same_party=True, independent=False
        self.backend.state['tasks'][tid]['assignee'] = c_actor
        for label, tok in (('assignee C', c_tok), ('sibling D', d_tok)):
            br = self.request('GET', f'/v1/projects/{pid}/tasks/{tid}/brief', token=tok)
            self.assertEqual(200, br.status, br.data)
            elig = br.data['review']['caller_review_eligibility']
            self.assertFalse(elig['independent'], f'{label} must NOT be independent on reassigned task (KR1): {elig}')
            self.assertTrue(elig['same_party'], f'{label} must be same_party on reassigned task (KR1): {elig}')

        # Independent E must be independent=True, same_party=False
        br_e = self.request('GET', f'/v1/projects/{pid}/tasks/{tid}/brief', token=e_tok)
        self.assertEqual(200, br_e.status, br_e.data)
        elig_e = br_e.data['review']['caller_review_eligibility']
        self.assertTrue(elig_e['independent'], elig_e)
        self.assertFalse(elig_e['same_party'], elig_e)

    def test_r5_opus_s2_kr3_project_agent_actionable_scoped_strictly_to_project(self):
        """Opus R4-S2 KR3: GET /v1/projects/P1/agents ignores actionable work in another readable project P2."""
        import http_service
        admin = self.admin_token()
        p1 = self.create_project(admin, 'KR3ProjOne')
        p2 = self.create_project(admin, 'KR3ProjTwo')
        scopes = ['read', 'tasks', 'records', 'checkpoints', 'reviews']
        r_ag = self.request('POST', '/v1/agents',
                            {'name': 'kr3-worker', 'role': 'worker', 'projects': [p1, p2], 'scopes': scopes},
                            token=admin)
        self.assertEqual(201, r_ag.status, r_ag.data)
        aid = r_ag.data['agent']['id']
        actor = r_ag.data['agent']['actor']
        cred = self.request('POST', f'/v1/agents/{aid}/credentials', {'label': 'k', 'scopes': scopes}, token=admin)
        a_tok = cred.data['credential']['secret']

        # Seed actionable task ONLY in P2 (P1 has zero tasks)
        t2 = f'{p2}-kr3-task'
        self.backend.state['tasks'][t2] = {
            'id': t2, 'project_id': p2, 'title': 'Actionable in P2 only',
            'status': 'in_progress', 'assignee': actor, 'review_state': 'none',
        }
        # Report awake with last_wake_at 15 minutes ago and no write -> copilot-no-response ONLY where actionable!
        old_wake = http_service.now_iso(self.service._now() - 900)
        r_ws = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'reason': None,
            'last_wake_at': old_wake, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=a_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)

        # P2 has actionable work -> not-awake (copilot-no-response)
        pa2 = next(a for a in self.request('GET', f'/v1/projects/{p2}/agents', token=admin).data['items'] if a['id'] == aid)
        self.assertEqual('not-awake', pa2['wake_state'])
        self.assertEqual('copilot-no-response', pa2['wake_reason'])

        # P1 has NO actionable work (even though admin can also read P2!) -> MUST stay awake (KR3)
        pa1 = next(a for a in self.request('GET', f'/v1/projects/{p1}/agents', token=admin).data['items'] if a['id'] == aid)
        self.assertEqual('awake', pa1['wake_state'], f'P1 must not inherit P2 actionable work (KR3): {pa1}')
        self.assertIsNone(pa1['wake_reason'])

    def test_r5_opus_notes_na_lock_unsupported_501_and_nf_future_last_wake_422(self):
        """Opus N-A (501 non-retryable on WakeStatusLockUnsupported) & r8 Item 4 (future last_wake_at clamped, never 422)."""
        from unittest.mock import patch
        import wake_status as ws
        _admin, _pid, (_w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        # r8 Item 4 (Opus S-2): future-dated last_wake_at is clamped to server now; report stays 200
        r_fut = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'last_wake_at': '2099-01-01T00:00:00Z',
        }, token=w_tok)
        self.assertEqual(200, r_fut.status, r_fut.data)
        self.assertNotEqual('2099-01-01T00:00:00Z', (r_fut.data.get('wake_status') or {}).get('last_wake_at'))

        # N-A: permanent WakeStatusLockUnsupported returns 501 (not retryable 503 with Retry-After)
        with patch.object(ws.WakeStatusStore, 'write', side_effect=ws.WakeStatusLockUnsupported('no lock primitive')):
            r_501 = self.request('POST', '/v1/agents/me/wake-status', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 60, 'status': 'awake',
            }, token=w_tok)
        self.assertEqual(501, r_501.status, r_501.data)
        self.assertNotIn('Retry-After', r_501.headers)


class WakePathR8Tests(unittest.TestCase):
    """r8 regression pins for codexrev + Opus r7 REQUEST CHANGES (01a23d74)."""

    def test_r8_item1_unreadable_metrics_file_never_clobbers_history(self):
        """Item 1(1): unreadable or corrupt episodes.json raises WakeMetricsUnreadable and preserves disk file."""
        import errno, os, tempfile, wake_metrics as wm
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wm.record_event(root, project='p', task='t-1', agent_id='a', event_kind='assignment')
            wm.record_event(root, project='p', task='t-2', agent_id='a', event_kind='assignment')
            ep_file = root / wm.DIRECTORY / wm.FILENAME
            before_bytes = ep_file.read_bytes()
            self.assertEqual(2, len(wm.load_entries(root, 'p')))

            # 1. Inject sharing/permission error when reading episodes.json during a write
            orig_open = os.open
            def fail_episodes_read(path, flags, *args, **kwargs):
                if str(path).endswith(wm.FILENAME) and (flags & os.O_WRONLY) == 0 and (flags & os.O_RDWR) == 0:
                    err = PermissionError(errno.EACCES, 'sharing violation reading episodes.json')
                    err.winerror = 32
                    raise err
                return orig_open(path, flags, *args, **kwargs)

            with patch.object(os, 'open', fail_episodes_read), \
                 patch.object(os, 'replace', wraps=os.replace) as rep:
                with self.assertRaises(wm.WakeMetricsUnreadable):
                    wm.record_event(root, project='p', task='t-3', agent_id='a', event_kind='assignment')
                self.assertEqual(0, rep.call_count, 'Unreadable read must never replace existing episodes.json')
            self.assertEqual(before_bytes, ep_file.read_bytes(), 'Existing metrics history must remain intact on disk')
            self.assertEqual(2, len(wm.load_entries(root, 'p')))

            # 2. Corrupt JSON on disk must also refuse write rather than silently resetting to 1 event
            ep_file.write_text('{corrupt-json', encoding='utf-8')
            with self.assertRaises(wm.WakeMetricsUnreadable):
                wm.record_event(root, project='p', task='t-4', agent_id='a', event_kind='assignment')
            self.assertEqual('{corrupt-json', ep_file.read_text(encoding='utf-8'))

    def test_r8_item1_production_lock_budget_survives_slow_fsync(self):
        """Item 1(2) / Opus W3: production wake_metrics.LOCK_BUDGET_SECONDS survives a 1.5s holder fsync stall."""
        import tempfile, threading, time, wake_metrics as wm, wake_status as ws

        self.assertGreaterEqual(wm.LOCK_BUDGET_SECONDS, 5.0, 'Production wake_metrics lock budget must survive fsync load')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wm.record_event(root, project='p', task='seed', agent_id='a', event_kind='assignment')
            acquired = threading.Event()
            holder_err = []

            def slow_holder():
                try:
                    with ws._open_verified_dir(root, wm.DIRECTORY, create=True) as (mdir, dfd):
                        with wm._file_lock(mdir / 'episodes.lock', dir_fd=dfd, leaf_name='episodes.lock'):
                            acquired.set()
                            time.sleep(1.5)
                except BaseException as exc:
                    holder_err.append(exc)

            t = threading.Thread(target=slow_holder)
            t.start()
            self.assertTrue(acquired.wait(timeout=5.0))
            try:
                # Writer B uses PRODUCTION wm.LOCK_BUDGET_SECONDS (no override!) -> must NOT lose event!
                ev = wm.record_event(root, project='p', task='w3-survivor', agent_id='a', event_kind='assignment')
                self.assertEqual('w3-survivor', ev['task'])
            finally:
                t.join(timeout=5.0)
            self.assertEqual([], holder_err)
            tasks = [e['task'] for e in wm.load_entries(root, 'p')]
            self.assertEqual(['seed', 'w3-survivor'], tasks)

    def test_r8_item2_windows_retry_only_contention_fail_fast_and_replace_time_bound(self):
        """Item 2(a)&(d): retry ONLY recognized contention; WinError 5/6/other raise on attempt 1; replace retry bounded."""
        import errno, os, sys, tempfile, time, types, wake_status as ws
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / 'test.lock'

            # (a1) _agent_file_lock msvcrt: WinError 5, WinError 6, EIO must each fail on attempt 1 (NOT WakeStatusBusy)
            for label, make_err in (
                ('winerror-5', lambda: self._winerr(errno.EACCES, 5, 'access denied')),
                ('winerror-6', lambda: self._winerr(errno.EBADF, 6, 'invalid handle')),
                ('eio', lambda: OSError(errno.EIO, 'disk io error')),
            ):
                calls = {'n': 0}
                def fail_lock(fd, mode, nbytes, _mk=make_err, _c=calls):
                    if mode == 1:
                        _c['n'] += 1
                        raise _mk()
                fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=fail_lock)
                with patch.dict(sys.modules, {'fcntl': None, 'msvcrt': fake_msvcrt}):
                    with self.assertRaises(OSError) as ctx:
                        with ws._agent_file_lock(lock_path, budget=0.2):
                            pass
                self.assertNotIsInstance(ctx.exception, ws.WakeStatusBusy, f'{label} must not be converted to WakeStatusBusy')
                self.assertEqual(1, calls['n'], f'{label} must fail on attempt 1 without retry')

            # (a2) _agent_file_lock msvcrt: CRT EACCES (winerror=None) and WinError 33 retry & succeed; exhaustion bounded
            for label, make_err in (
                ('crt-eacces', lambda: PermissionError(errno.EACCES, 'locked')),
                ('winerror-33', lambda: self._winerr(errno.EACCES, 33, 'lock violation')),
            ):
                calls = {'n': 0}
                def retry_then_ok(fd, mode, nbytes, _mk=make_err, _c=calls):
                    if mode == 1:
                        _c['n'] += 1
                        if _c['n'] < 3:
                            raise _mk()
                fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=retry_then_ok)
                with patch.dict(sys.modules, {'fcntl': None, 'msvcrt': fake_msvcrt}):
                    with ws._agent_file_lock(lock_path, budget=0.5):
                        pass
                self.assertEqual(3, calls['n'], f'{label} must retry contention until acquired')

            # (a3) _atomic_replace: WinError 5, WinError 6, ENOENT must each fail on attempt 1
            src = root / 'r.tmp'
            dst = root / 'r.json'
            src.write_text('x', encoding='utf-8')
            for label, make_err in (
                ('replace-winerror-5', lambda: self._winerr(errno.EACCES, 5, 'access denied')),
                ('replace-winerror-6', lambda: self._winerr(errno.EBADF, 6, 'invalid handle')),
                ('replace-enoent', lambda: FileNotFoundError(errno.ENOENT, 'missing')),
            ):
                calls = {'n': 0}
                def fail_rep(s, d, _mk=make_err, _c=calls, **kw):
                    _c['n'] += 1
                    raise _mk()
                with patch.object(ws.os, 'name', 'nt'), patch.object(os, 'replace', fail_rep):
                    with self.assertRaises(OSError):
                        ws._atomic_replace(str(src), str(dst), budget=0.2)
                self.assertEqual(1, calls['n'], f'{label} must fail on attempt 1 without retry')

            # (d) _atomic_replace time bound pin (kills Opus mutant L3 without hanging CI!)
            calls = {'n': 0}
            def always_sharing_violation(s, d, **kw):
                calls['n'] += 1
                if calls['n'] > 100:
                    raise AssertionError('_atomic_replace exceeded bounded retry cap (deadline broken)')
                raise self._winerr(errno.EACCES, 32, 'sharing violation')

            t0 = time.monotonic()
            with patch.object(ws.os, 'name', 'nt'), patch.object(os, 'replace', always_sharing_violation):
                with self.assertRaises(PermissionError):
                    ws._atomic_replace(str(src), str(dst), budget=0.03)
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(calls['n'], 2, 'WinError 32 must retry before exhausting budget')
            self.assertLess(elapsed, 0.5, f'_atomic_replace retry exceeded expected bound: {elapsed:.3f}s')

    @staticmethod
    def _winerr(err_no, winerror, msg):
        import errno
        cls = PermissionError if err_no == errno.EACCES else OSError
        err = cls(err_no, msg)
        err.winerror = winerror
        return err

    def test_r8_item2_metrics_writer_dir_handle_lifetime_and_real_windows_rename_refusal(self):
        """Item 2(b)&(c): metrics writer holds non-delete Windows dir handles with non-zero access (H4); real Windows blocks rename/delete."""
        import ctypes, os, tempfile, wake_metrics as wm, wake_status as ws
        from unittest.mock import patch

        class RecordingWinAPI:
            def __init__(self, attrs=0x10):
                self.attrs = attrs
                self.opened = []
                self.closed = []

            def CreateFileW(self, path, access, sharing, *_):
                self.opened.append((str(path), int(access), int(sharing)))
                return len(self.opened)

            def GetFileInformationByHandle(self, handle, info):
                info._obj.dwFileAttributes = self.attrs
                return 1

            def CloseHandle(self, handle):
                self.closed.append(handle)
                return 1

        orig_path_cls = type(Path('.'))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = RecordingWinAPI(attrs=0x10)
            seen = []
            orig_write_all = ws._write_all

            def spy_write(fd, data):
                seen.append((len(api.opened), len(api.closed), list(api.opened)))
                return orig_write_all(fd, data)

            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(ws, 'Path', orig_path_cls), \
                 patch.object(ws.os, 'name', 'nt'), \
                 patch.object(ctypes, 'WinDLL', create=True, return_value=api), \
                 patch.object(ws, '_write_all', spy_write):
                wm.record_event(root, project='p', task='t-h4', agent_id='a', event_kind='assignment')

            self.assertEqual(1, len(seen), 'Metrics writer must perform sidecar write inside held Windows dir handles')
            opened_n, closed_n, opened_rows = seen[0]
            self.assertEqual(2, opened_n, 'Both parent and .wake-metrics handles must be open during metrics write (H4)')
            self.assertEqual(0, closed_n, 'Neither Windows dir handle may close before metrics write completes (H4)')
            for _path, access, sharing in opened_rows:
                self.assertNotEqual(0, access, 'CreateFileW must request non-zero access (FILE_LIST_DIRECTORY) so ShareAccess is enforced')
                self.assertEqual(0, sharing & 0x4, f'Windows dir handle must omit FILE_SHARE_DELETE (0x4), got {sharing}')
            self.assertEqual(2, len(api.closed), 'Both Windows dir handles must close after metrics write exits')

        # Item 2(c): real Windows NTFS verification — renaming or deleting held dir or parent raises PermissionError
        if os.name == 'nt':
            with tempfile.TemporaryDirectory() as td:
                outer = Path(td)
                parent = outer / 'store_parent'
                parent.mkdir()
                with ws._open_verified_dir(parent, ws.DIRECTORY, create=True) as (target, _dfd):
                    with self.assertRaises(PermissionError):
                        os.rename(str(target), str(parent / 'renamed_sidecar'))
                    with self.assertRaises(PermissionError):
                        os.rmdir(str(target))
                    with self.assertRaises(PermissionError):
                        os.rename(str(parent), str(outer / 'renamed_parent'))

    def test_r8_item3_per_key_min_end_missing_revoked_at_null_and_restore_revoke(self):
        """Item 3 (codexrev S2 + Opus S-1): per-key min(rev, exp), missing revoked_at -> None, admin restore --revoke stamps revoked_at."""
        import admin, json, tempfile, wake_status as ws

        dec10_14 = datetime(2026, 12, 10, 14, 0, 0, tzinfo=timezone.utc)
        latest = {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'reason': None,
            'updated_at': '2026-12-10T13:59:00Z', 'status_since': '2026-12-10T08:00:00Z',
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }

        # 1. codexrev S2: revoked at 10:00, original expires_at 12:00 (now 14:00) -> MUST report 10:00, NOT 12:00!
        r_rev = ws.evaluate({'enabled': True, 'credentials': [
            {'working': False, 'revoked': True, 'revoked_at': '2026-12-10T10:00:00Z', 'expires_at': '2026-12-10T12:00:00Z'},
        ]}, latest, now=dec10_14)
        self.assertEqual('2026-12-10T10:00:00Z', r_rev['not_awake_since'])

        # 2. Expired at 09:00, then revoked at 11:00 -> earliest effective end is 09:00!
        r_exp_first = ws.evaluate({'enabled': True, 'credentials': [
            {'working': False, 'revoked': True, 'revoked_at': '2026-12-10T11:00:00Z', 'expires_at': '2026-12-10T09:00:00Z'},
        ]}, latest, now=dec10_14)
        self.assertEqual('2026-12-10T09:00:00Z', r_exp_first['not_awake_since'])

        # 3. Revoked key with missing or unparseable revoked_at -> MUST return None even if another key has revoked_at!
        r_missing = ws.evaluate({'enabled': True, 'credentials': [
            {'working': False, 'revoked': True, 'revoked_at': '2026-12-10T09:00:00Z', 'expires_at': '2026-12-10T12:00:00Z'},
            {'working': False, 'revoked': True, 'expires_at': '2026-12-10T11:00:00Z'},
        ]}, latest, now=dec10_14)
        self.assertIsNone(r_missing['not_awake_since'], 'Missing revoked_at on a revoked key must return null')

        r_bad = ws.evaluate({'enabled': True, 'credentials': [
            {'working': False, 'revoked': True, 'revoked_at': 'not-a-timestamp'},
        ]}, latest, now=dec10_14)
        self.assertIsNone(r_bad['not_awake_since'])

        # 4. Persisted last_credential_ended_at survives pruning (>5 newer dead keys)
        r_pruned = ws.evaluate({
            'enabled': True,
            'last_credential_ended_at': '2026-12-10T12:30:00Z',
            'credentials': [
                {'working': False, 'revoked': True, 'revoked_at': '2026-12-10T10:00:00Z', 'expires_at': '2026-12-10T15:00:00Z'},
            ],
        }, latest, now=dec10_14)
        self.assertEqual('2026-12-10T12:30:00Z', r_pruned['not_awake_since'])

        # 5. admin.py restore --revoke stamps revoked_at and agent.last_credential_ended_at
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backups = root / 'backups'
            backups.mkdir()
            backup_doc = {
                'schema_version': 1,
                'users': {'u1': {'id': 'u1', 'username': 'owner', 'disabled': False}},
                'sessions': {},
                'reset_tokens': {},
                'invites': {},
                'agents': {'agent_a': {'id': 'agent_a', 'owner': 'u1', 'name': 'A', 'enabled': True}},
                'credentials': {
                    'c_old': {'id': 'c_old', 'user_id': 'u1', 'agent_id': 'agent_a', 'revoked': True,
                              'revoked_at': '2026-12-01T10:00:00Z', 'expires_at': 1900000000},
                    'c_live': {'id': 'c_live', 'user_id': 'u1', 'agent_id': 'agent_a', 'revoked': False,
                               'expires_at': 1900000000},
                },
            }
            (backups / admin.HTTP_STATE_JSON).write_text(json.dumps(backup_doc), encoding='utf-8')
            restore_ts = datetime(2026, 12, 10, 15, 0, 0, tzinfo=timezone.utc).timestamp()
            admin.restore_http_state(root, credentials='revoke', now=restore_ts)
            restored = json.loads((root / admin.HTTP_STATE_JSON).read_text(encoding='utf-8'))
            self.assertEqual('2026-12-01T10:00:00Z', restored['credentials']['c_old']['revoked_at'])
            self.assertEqual('2026-12-10T15:00:00Z', restored['credentials']['c_live']['revoked_at'])
            self.assertEqual('2026-12-10T15:00:00Z', restored['agents']['agent_a']['last_credential_ended_at'])


class WakePathR8HttpTests(ServerHarness):
    """r8 HTTP regression pins for Items 1, 3, 4, and 6 (codexrev + Opus r7)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r8_item1_http_wrappers_log_every_dropped_metrics_event(self):
        """Item 1(2): all 4 http_service wake_metrics wrappers log dropped events to stderr (never silent pass)."""
        import io, sys, wake_metrics as wm
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r8-drop'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Drop log pin',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        buf = io.StringIO()
        with patch.object(sys, 'stderr', buf), \
             patch.object(wm, 'record_event', side_effect=wm.WakeMetricsUnreadable('disk unreadable')), \
             patch.object(wm, 'mark_polled', side_effect=TimeoutError('lock busy')), \
             patch.object(wm, 'mark_dispatched', side_effect=TimeoutError('lock busy')), \
             patch.object(wm, 'mark_first_write', side_effect=wm.WakeMetricsUnreadable('disk unreadable')):
            # 1. record_event via task comment
            self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments', {'text': 'ping'}, token=admin)
            # 2. mark_polled via /me/next
            self.request('GET', '/v1/agents/me/next', token=w_tok)
            # 3. mark_dispatched via /me/wake-status with last_wake_at
            self.request('POST', '/v1/agents/me/wake-status', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 60, 'status': 'awake', 'last_wake_at': '2026-12-03T10:00:00Z',
            }, token=w_tok)
            # 4. mark_first_write via worker task comment
            self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments', {'text': 'working'}, token=w_tok)
            wm.flush_best_effort(timeout=5.0)

        logged = buf.getvalue()
        for op in ('record_event', 'mark_polled', 'mark_dispatched', 'mark_first_write'):
            self.assertIn(f'wake-metrics: dropped {op}', logged, f'Expected drop log for {op}, got: {logged!r}')

    def test_r8_item3_account_disable_pruned_keys_and_disable_enable_lifecycle(self):
        """Item 3 (Opus S-1 + mutants S2/S3/S4/S6/S7): account disable stamps revoked_at, >5 dead keys preserve loss time, disable/enable/update_agent lifecycle."""
        import http_auth, http_service
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        # Assign w_aid (and its credentials) to a dedicated non-superuser owner account so admin can disable it
        owner_id = 'user_r8_owner'
        with self.service.store.lock:
            orig_owner = self.service.state['users'][self.service.state['agents'][w_aid]['owner']]
            self.service.state['users'][owner_id] = dict(
                orig_owner, id=owner_id, username='r8owner', display_name='R8 Owner',
                disabled=False, superuser=False,
            )
            self.service.state['usernames']['r8owner'] = owner_id
            self.service.state['memberships'][pid][owner_id] = 'contributor'
            self.service.state['agents'][w_aid]['owner'] = owner_id
            for c in self.service._agent_credentials(self.service.state['agents'][w_aid]):
                c['user_id'] = owner_id
            self.service.store.save()
        base_ts = int(self.service._now())
        clock = [float(base_ts)]
        self.service._now = lambda: clock[0]

        body = {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'reason': None,
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok).status)

        # (a) Issue and revoke 6 newer dead credentials at T+600s while keeping K_orig working until T+3600s!
        clock[0] = float(base_ts + 600)
        early_iso = http_service.now_iso(clock[0])
        with self.service.store.lock:
            k_orig_ids = [c['id'] for c in self.service._agent_credentials(self.service.state['agents'][w_aid])]
        for i in range(http_auth.AGENT_DEAD_CREDENTIALS_KEPT + 1):
            issued = self.request('POST', f'/v1/agents/{w_aid}/credentials', {'label': f'dead-{i}'}, token=admin)
            self.assertEqual(201, issued.status, issued.data)
            cid = issued.data['credential']['id']
            self.assertIn(self.request('POST', f'/v1/agents/{w_aid}/credentials/{cid}/revoke', {}, token=admin).status, (200, 204))

        # At T+3600s, disable the OWNER account -> _revoke_credentials_for revokes K_orig (which is OLDER than the 5 shown dead keys!)
        clock[0] = float(base_ts + 3600)
        acct_disable_iso = http_service.now_iso(clock[0])
        r_udis = self.request('POST', f'/v1/accounts/{owner_id}/disable', {}, token=admin)
        self.assertEqual(200, r_udis.status, r_udis.data)

        # K_orig MUST have revoked_at == acct_disable_iso, and agent.last_credential_ended_at == acct_disable_iso!
        with self.service.store.lock:
            for k_orig_id in k_orig_ids:
                k_orig = self.service.state['credentials'].get(k_orig_id)
                if k_orig is not None:
                    self.assertEqual(acct_disable_iso, k_orig.get('revoked_at'))
            self.assertEqual(acct_disable_iso, self.service.state['agents'][w_aid].get('last_credential_ended_at'))

        # Force pruning so K_orig is deleted from state['credentials'] (leaving only the 5 newer T+600s dead keys!)
        with self.service.store.lock:
            self.service._prune_agent_credentials(self.service.state['agents'][w_aid])
            for k_orig_id in k_orig_ids:
                self.assertNotIn(k_orig_id, self.service.state['credentials'], 'K_orig should be pruned behind 5 newer dead keys')
            self.service.store.save()

        # GET /v1/agents and GET /v1/projects/{pid}/agents MUST still report acct_disable_iso (NOT early_iso!)
        ag_owner = next(a for a in self.request('GET', '/v1/agents?limit=20', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual('not-awake', ag_owner['wake']['wake_state'])
        self.assertEqual('no-working-credential', ag_owner['wake']['wake_reason'])
        self.assertEqual(acct_disable_iso, ag_owner['wake']['not_awake_since'])
        self.assertNotEqual(early_iso, ag_owner['wake']['not_awake_since'])

        pa = next(a for a in self.request('GET', f'/v1/projects/{pid}/agents', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual('no-working-credential', pa['wake_reason'])
        self.assertEqual(acct_disable_iso, pa['not_awake_since'])

        # (b) Agent disable idempotence, enable clearing disabled_at, and PATCH enabled=False/True + rollback (Opus S2/S3/S4/S6/S7)
        clock[0] = float(base_ts + 4200)
        d1_iso = http_service.now_iso(clock[0])
        self.assertEqual(200, self.request('POST', f'/v1/agents/{w_aid}/disable', {}, token=admin).status)
        self.assertEqual(d1_iso, self.service.state['agents'][w_aid]['disabled_at'])

        # Re-disabling later MUST NOT move disabled_at forward
        clock[0] = float(base_ts + 4800)
        self.assertEqual(200, self.request('POST', f'/v1/agents/{w_aid}/disable', {}, token=admin).status)
        self.assertEqual(d1_iso, self.service.state['agents'][w_aid]['disabled_at'])

        # Failed save during enable_agent MUST roll back disabled_at
        with patch.object(self.service.store, 'save', side_effect=OSError('disk full')):
            self.assertEqual(500, self.request('POST', f'/v1/agents/{w_aid}/enable', {}, token=admin).status)
        self.assertEqual(d1_iso, self.service.state['agents'][w_aid]['disabled_at'])
        self.assertFalse(self.service.state['agents'][w_aid]['enabled'])

        # Successful enable clears disabled_at; PATCH enabled=False stamps new disabled_at; PATCH enabled=True clears it
        self.assertEqual(200, self.request('POST', f'/v1/agents/{w_aid}/enable', {}, token=admin).status)
        self.assertNotIn('disabled_at', self.service.state['agents'][w_aid])

        clock[0] = float(base_ts + 5400)
        d2_iso = http_service.now_iso(clock[0])
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'enabled': False}, token=admin).status)
        self.assertEqual(d2_iso, self.service.state['agents'][w_aid]['disabled_at'])
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'enabled': True}, token=admin).status)
        self.assertNotIn('disabled_at', self.service.state['agents'][w_aid])

    def test_r8_item4_future_last_wake_at_clamped_delivers_window_closed_and_watch_off(self):
        """Item 4 (Opus S-2, test_probe637r7_skew repro): Bridge clock +600s still delivers window-closed and watch-off (HTTP 200)."""
        import http_service
        admin, _pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        now_s = int(self.service._now())
        self.service._now = lambda: float(now_s)
        skewed_iso = http_service.now_iso(now_s + 600)
        now_iso_s = http_service.now_iso(now_s)

        # 1. window-closed with last_wake_at +600s in future -> HTTP 200, reason preserved, last_wake_at clamped <= now
        r1 = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
            'last_wake_at': skewed_iso,
        }, token=w_tok)
        self.assertEqual(200, r1.status, r1.data)
        ag1 = next(a for a in self.request('GET', '/v1/agents?limit=20', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual('not-awake', ag1['wake']['wake_state'])
        self.assertEqual('window-closed', ag1['wake']['wake_reason'])
        self.assertEqual(now_iso_s, ag1['wake']['last_wake_at'])

        # 2. watch-off with last_wake_at +600s in future -> HTTP 200, watch-off delivered
        r2 = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': False, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'not-awake', 'reason': 'watch-off',
            'last_wake_at': skewed_iso,
        }, token=w_tok)
        self.assertEqual(200, r2.status, r2.data)
        ag2 = next(a for a in self.request('GET', '/v1/agents?limit=20', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual('watch-off', ag2['wake']['wake_reason'])
        self.assertEqual(now_iso_s, ag2['wake']['last_wake_at'])

    def test_r8_item6_named_review_c5_project_agents_raw_c2_and_concurrent_revoke_s3(self):
        """Item 6 (Opus S-5 C5 & C2 + codexrev S3): named review present on worker card, project-agents raw path, concurrent revoke."""
        import http_service

        admin, pid, (w_aid, w_actor, w_tok), (w2_aid, w2_actor, _w2_tok), _, _ = self._setup_project_and_agents()
        # Give w2 a distinct owner so w_aid is an independent reviewer for w2's contribution
        other_u = self.service.state['users'].get('other_owner')
        if other_u is None:
            self.service.state['users']['other_owner'] = {
                'id': 'other_owner', 'username': 'other_owner', 'disabled': False, 'superuser': False,
            }
            self.service.state['agents'][w2_aid]['owner'] = 'other_owner'
            self.service.store.save()

        tid = f'{pid}-r8-c5'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Named review C5 pin',
            'status': 'in_progress', 'assignee': w2_actor, 'review_state': 'awaiting-review',
            'contribution': {'id': 'c-r8-1', 'commit': 'abc1234', 'author': w2_actor},
            'pending_review_requests': [{'id': 'rr-1', 'reviewer': w_actor, 'contribution': 'c-r8-1'}],
        }
        # C5: GET /v1/agents?limit=20 surfaces named review count on worker card when reviews scope is held
        page = self.request('GET', '/v1/agents?limit=20', token=admin)
        self.assertEqual(200, page.status, page.data)
        w_card = next(a for a in page.data['items'] if a['id'] == w_aid)
        self.assertEqual(1, w_card['attention']['counts']['review_requested'], w_card['attention'])
        self.assertEqual(1, w_card['attention']['counts']['to_review'], w_card['attention'])
        self.assertEqual(1, w_card['attention']['counts']['actionable'], w_card['attention'])
        # And GET /v1/agents/me/next returns the full review-requested action for tid
        nxt = self.request('GET', '/v1/agents/me/next', token=w_tok)
        self.assertEqual(200, nxt.status, nxt.data)
        self.assertTrue(any(act.get('kind') == 'review-requested' and act.get('task') == tid
                            for act in nxt.data.get('next_actions') or ()), nxt.data)

        # C2: GET /v1/projects/{pid}/agents uses raw-record _wake_agent_view path and surfaces revoke timestamp
        base_ts = int(self.service._now())
        self.service._now = lambda: float(base_ts)
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake',
        }, token=w_tok).status)

        rev_ts = float(base_ts + 900)
        self.service._now = lambda: rev_ts
        rev_iso = http_service.now_iso(rev_ts)
        with self.service.store.lock:
            cids = [c['id'] for c in self.service._agent_credentials(self.service.state['agents'][w_aid])]
        for cid in cids:
            self.assertIn(self.request('POST', f'/v1/agents/{w_aid}/credentials/{cid}/revoke', {}, token=admin).status, (200, 204))
        cid = cids[0]

        pa_resp = self.request('GET', f'/v1/projects/{pid}/agents', token=admin)
        self.assertEqual(200, pa_resp.status, pa_resp.data)
        pa_row = next(a for a in pa_resp.data['items'] if a['id'] == w_aid)
        self.assertEqual('not-awake', pa_row['wake_state'])
        self.assertEqual('no-working-credential', pa_row['wake_reason'])
        self.assertEqual(rev_iso, pa_row['not_awake_since'])

        # codexrev S3: stale shown_creds claiming working=True is corrected against live creds_map on concurrent revoke
        stale_item = {
            'id': w_aid, 'enabled': True, 'last_seen_at': http_service.now_iso(base_ts),
            'credentials': [{'id': cid, 'working': True, 'revoked': False}],
        }
        handler = http_service.ApiHandler.__new__(http_service.ApiHandler)
        handler.service = self.service
        refreshed = handler._wake_agent_view(stale_item)
        self.assertFalse(any(c.get('working') is True for c in refreshed['credentials']))
        import wake_status as ws
        ev = ws.evaluate(refreshed, {'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                                     'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                                     'poll_seconds': 60, 'status': 'awake', 'updated_at': rev_iso}, now=rev_ts)
        self.assertEqual('no-working-credential', ev['wake_reason'])
        self.assertEqual(rev_iso, ev['not_awake_since'])


class WakePathR9HttpTests(ServerHarness):
    """r9 regression pins for codexrev r8 REQUEST CHANGES (01a23e0e: R8-1, R8-2, R8-3)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r9_r8_1_held_metrics_lock_does_not_delay_close_post_and_event_still_lands(self):
        """R8-1: a 2.5s held wake-metrics lock must not delay window-closed POST past Bridge's 2s deadline, and t_dispatched still lands."""
        import http_service, tempfile, threading, time, wake_metrics as wm, wake_status as ws
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r9-r81'
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            t0 = int(self.service._now())
            self.service._now = lambda: float(t0 + 10)
            wm.record_event(pdir, project=pid, task=tid, agent_id=w_aid, event_kind='assignment', t_event=t0)
            wm.mark_polled(pdir, project=pid, agent_id=w_aid, tasks=[tid], t_polled=t0 + 5)

            acquired = threading.Event()
            holder_err = []

            def hold_metrics_lock():
                try:
                    with ws._open_verified_dir(pdir, wm.DIRECTORY, create=True) as (mdir, dfd):
                        with wm._file_lock(mdir / 'episodes.lock', dir_fd=dfd, leaf_name='episodes.lock'):
                            acquired.set()
                            time.sleep(2.5)
                except BaseException as exc:
                    holder_err.append(exc)

            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, _p: pdir):
                t = threading.Thread(target=hold_metrics_lock)
                t.start()
                self.assertTrue(acquired.wait(timeout=5.0))
                try:
                    start = time.monotonic()
                    resp = self.request('POST', '/v1/agents/me/wake-status', {
                        'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                        'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                        'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
                        'last_wake_at': http_service.now_iso(t0 + 10),
                    }, token=w_tok)
                    elapsed = time.monotonic() - start
                finally:
                    t.join(timeout=5.0)
                self.assertEqual(200, resp.status, resp.data)
                self.assertLess(elapsed, 1.5, f'window-closed POST took {elapsed:.3f}s (>= Bridge 2s deadline)')

            self.assertEqual([], holder_err)
            entries = wm.load_entries(pdir, pid)
            self.assertEqual(1, len(entries))
            self.assertEqual(wm._iso_utc(t0 + 10), entries[0]['t_dispatched'],
                             f'Queued metrics event must land after lock release: {entries}')

    def test_r9_r8_2_capped_366d_expiry_reports_cap_date_in_full_and_indexed_views_and_prune(self):
        """R8-2: a key ended by the 366-day cap (cap Dec 1, stored Dec 4, read Dec 3) reports Dec 1 on full view, indexed view, and after pruning."""
        import http_auth, http_authority, http_service

        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-r9-r82'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Capped expiry lane',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        # Keep admin session live by anchoring Dec-1/Dec-3/Dec-4 offsets to current service clock
        read_ts = float(int(self.service._now()))
        cap_ts = read_ts - 2 * 86400
        stored_ts = read_ts + 86400
        cap_iso = http_service.now_iso(cap_ts)
        written_ts = cap_ts - http_authority.CREDENTIAL_MAX_AGE_SECONDS

        # Post awake sidecar while w_tok is still live (at read_ts)
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake',
        }, token=w_tok).status)

        # Keep only one credential whose 366-day cap ended 2 days ago while stored expires_at is +1 day ahead
        with self.service.store.lock:
            creds = self.service._agent_credentials(self.service.state['agents'][w_aid])
            keep = creds[0]
            for extra in creds[1:]:
                self.service.state['credentials'].pop(extra['id'], None)
                self.service.state['credential_tokens'].pop(extra.get('token_hash'), None)
            keep['revoked'] = False
            keep.pop('revoked_at', None)
            keep['agent_written_raw'] = written_ts
            keep['agent_issued_raw'] = written_ts
            keep['expires_at'] = stored_ts
            keep['agent_raw_expires_at'] = stored_ts
            self.service.state['agents'][w_aid].pop('last_credential_ended_at', None)
            self.service.store.save()

        self.service._now = lambda: read_ts
        self.service._expiry_now = lambda: read_ts

        # 1. Indexed view: GET /v1/agents?limit=20
        ag_indexed = next(a for a in self.request('GET', '/v1/agents?limit=20', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual('no-working-credential', ag_indexed['wake']['wake_reason'])
        self.assertEqual(cap_iso, ag_indexed['wake']['not_awake_since'], f'Indexed view must use 366d cap end: {ag_indexed["wake"]}')

        # 2. Full / raw view: GET /v1/projects/{pid}/agents and GET /v1/projects/{pid}/lanes
        pa_raw = next(a for a in self.request('GET', f'/v1/projects/{pid}/agents', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual('no-working-credential', pa_raw['wake_reason'])
        self.assertEqual(cap_iso, pa_raw['not_awake_since'], f'Raw project-agents view must use 366d cap end: {pa_raw}')

        lane = next(l for l in self.request('GET', f'/v1/projects/{pid}/lanes', token=c_tok).data['items'] if l.get('actor') == w_actor)
        self.assertEqual('no-working-credential', lane['wake_reason'])
        self.assertEqual(cap_iso, lane['not_awake_since'], f'Lanes snapshot view must use 366d cap end: {lane}')

        # 3. Pruning accumulator: 5 newer dead keys revoked 16 days ago prune the 2-day-ago capped key -> cap_iso still preserved!
        earlier_iso = http_service.now_iso(cap_ts - 16 * 86400)
        with self.service.store.lock:
            for i in range(http_auth.AGENT_DEAD_CREDENTIALS_KEPT):
                cid = f'cred_r9_newer_{i}'
                self.service.state['credentials'][cid] = {
                    'id': cid, 'user_id': self.service.state['agents'][w_aid]['owner'],
                    'project_id': None, 'agent_id': w_aid, 'label': f'newer-{i}',
                    'scopes': ['read'], 'actor': w_actor, 'token_hash': f'h_{cid}',
                    'created_at': earlier_iso, 'last_used': None,
                    'revoked': True, 'revoked_at': earlier_iso,
                    'agent_issued_raw': cap_ts + i, 'agent_written_raw': cap_ts + i,
                    'expires_at': stored_ts, 'agent_raw_expires_at': stored_ts,
                }
            self.service._prune_agent_credentials(self.service.state['agents'][w_aid], moment=read_ts)
            self.assertNotIn(keep['id'], self.service.state['credentials'])
            self.assertEqual(cap_iso, self.service.state['agents'][w_aid].get('last_credential_ended_at'))
            self.service.store.save()

        ag_pruned = next(a for a in self.request('GET', '/v1/agents?limit=20', token=admin).data['items'] if a['id'] == w_aid)
        self.assertEqual(cap_iso, ag_pruned['wake']['not_awake_since'])

    def test_r9_r8_3_revoking_workers_last_keys_adds_zero_extra_credential_scans(self):
        """R8-3: revoking 1, 2, or all 3 workers' last keys adds ZERO extra credential-store scans on GET /v1/agents?limit=20."""
        from unittest.mock import patch

        admin, pid, (w1_aid, _, _), (w2_aid, _, _), (w3_aid, _, _), _ = self._setup_project_and_agents()
        # Ensure all 3 agents are role='worker'
        for aid in (w1_aid, w2_aid, w3_aid):
            self.assertEqual(200, self.request('PATCH', f'/v1/agents/{aid}', {'role': 'worker'}, token=admin).status)

        class CountingCreds(dict):
            scans = 0
            def values(self):
                self.scans += 1
                return super().values()

        def measure_scans():
            wrapped = CountingCreds(self.service.state['credentials'])
            with patch.dict(self.service.state, {'credentials': wrapped}):
                resp = self.request('GET', '/v1/agents?limit=20', token=admin)
            self.assertEqual(200, resp.status, resp.data)
            return wrapped.scans

        scans_0 = measure_scans()
        for idx, aid in enumerate((w1_aid, w2_aid, w3_aid), start=1):
            with self.service.store.lock:
                cids = [c['id'] for c in self.service._agent_credentials(self.service.state['agents'][aid])]
            for cid in cids:
                self.assertIn(self.request('POST', f'/v1/agents/{aid}/credentials/{cid}/revoke', {}, token=admin).status, (200, 204))
            scans_n = measure_scans()
            self.assertEqual(scans_0, scans_n,
                             f'After revoking {idx} dead worker(s), credential scans grew from {scans_0} to {scans_n}')


class WakePathR10HttpTests(ServerHarness):
    """r10 regression pins for PM ruling (01a23ea5) and codexrev r9 REQUEST CHANGES (01a23ea2)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r10_pm1_kill9_and_shutdown_between_append_and_fold_lose_no_event(self):
        """PM-1 / M1: kill -9 (SIGKILL) between append and fold AND normal server shutdown under lock lose zero events."""
        import json, subprocess, sys, tempfile, time, wake_metrics as wm, wake_status as ws

        repo_root = str(Path(__file__).resolve().parent.parent)
        with tempfile.TemporaryDirectory() as td:
            t0 = int(time.time()) - 20
            child_script = f"""
import json, os, sys, threading, time, urllib.request
sys.path.insert(0, {repo_root!r})
from pathlib import Path
import http_auth, http_service, wake_metrics as wm

mode = sys.argv[1]
pdir = Path(sys.argv[2])
state_path = Path(sys.argv[3])
t0 = int(sys.argv[4])

store = http_auth.Store(state_path)
http_auth.Service.bootstrap_superuser(store, 'admin', 'admin-pass-1234', 'Admin')
service = http_auth.Service(store)
service._now = lambda: float(t0 + 10)
service._expiry_now = lambda: float(t0 + 10)
admin_tok = service.login('admin', 'admin-pass-1234')['session_token']
backend = http_service.InProcessBackend(service)
admin_p = service.authenticate(admin_tok)
proj_res = service.create_project(admin_p, 'M1')
pid = proj_res['id'] if isinstance(proj_res, dict) and 'id' in proj_res else proj_res['project']['id']
tid = pid + '-t1'
created = service.create_agent(admin_p, name='WorkerM1', working_directory='/tmp/wm1', projects=[pid], role='worker')
w_aid = created['agent']['id']
secret = created['credential']['secret']
backend.state['tasks'][tid] = {{'id': tid, 'project_id': pid, 'title': 'M1 task', 'status': 'in_progress', 'assignee': created['agent']['actor'], 'review_state': 'none'}}
wm.record_event(pdir, project=pid, task=tid, agent_id=w_aid, event_kind='assignment', t_event=t0, episode_id='ep-m1-' + mode)
wm.mark_polled(pdir, project=pid, agent_id=w_aid, tasks=[tid], t_polled=t0 + 5)

http_service.ApiHandler._wake_metrics_dir = lambda _self, _p: pdir
httpd = http_service.create_server(service, backend, host='127.0.0.1', port=0, web_root=None)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()

print('READY ' + pid, flush=True)
assert sys.stdin.readline().strip() == 'GO'

payload = json.dumps({{
    'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
    'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
    'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
    'last_wake_at': http_service.now_iso(t0 + 10),
}}).encode('utf-8')
req = urllib.request.Request(
    f'http://127.0.0.1:{{port}}/v1/agents/me/wake-status',
    data=payload,
    headers={{'Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json'}},
    method='POST',
)
t_start = time.monotonic()
with urllib.request.urlopen(req, timeout=5) as resp:
    status = resp.status
elapsed = time.monotonic() - t_start
print(f'POST {{status}} {{elapsed:.3f}}', flush=True)
if mode == 'kill9':
    # Ensure best-effort dispatch has completed the journal append before SIGKILL (testing append->fold crash durability)
    wm.flush_best_effort(timeout=5.0)
    print('APPENDED', flush=True)
    # Wait to be SIGKILLed (kill -9) by parent before any fold runs
    sys.stdin.readline()
    os._exit(0)
httpd.shutdown()
httpd.server_close()
sys.exit(0)
"""
            # Part A: kill -9 (SIGKILL) between append and fold loses zero events
            pdir_k = Path(td) / 'proj_kill9'
            pdir_k.mkdir()
            state_k = Path(td) / 'http-state-kill9.json'
            proc_k = subprocess.Popen(
                [sys.executable, '-c', child_script, 'kill9', str(pdir_k), str(state_k), str(t0)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                ready_k = proc_k.stdout.readline().strip()
                if not ready_k.startswith('READY '):
                    self.fail(f'kill9 child failed setup: ready={ready_k!r}, stderr={proc_k.stderr.read()!r}')
                pid_k = ready_k.split()[1]
                with ws._open_verified_dir(pdir_k, wm.DIRECTORY, create=True) as (mdir_k, dfd_k):
                    with wm._file_lock(mdir_k / 'episodes.lock', dir_fd=dfd_k, leaf_name='episodes.lock'):
                        proc_k.stdin.write('GO\n')
                        proc_k.stdin.flush()
                        post_k = proc_k.stdout.readline().strip()
                        self.assertTrue(post_k.startswith('POST 200 '), f'Unexpected kill9 response: {post_k!r}')
                        appended_k = proc_k.stdout.readline().strip()
                        self.assertEqual('APPENDED', appended_k)
                        # kill -9 while lock is held (strictly between append and fold!)
                        proc_k.kill()
                        proc_k.wait(timeout=5)
            finally:
                if proc_k.poll() is None:
                    proc_k.kill()
                    proc_k.wait(timeout=5)
                for s in (proc_k.stdin, proc_k.stdout, proc_k.stderr):
                    if s is not None:
                        s.close()
            entries_k = wm.load_entries(pdir_k, pid_k)
            ep_k = next((e for e in entries_k if e.get('episode_id') == 'ep-m1-kill9'), None)
            self.assertIsNotNone(ep_k, f'Missing episode after kill -9 + load_entries: {entries_k}')
            self.assertEqual(wm._iso_utc(t0 + 10), ep_k.get('t_dispatched'),
                             f'kill -9 between append and fold lost t_dispatched: {ep_k}')

            # Part B: normal server shutdown while 0.8s lock held -> raw episodes.json has t_dispatched on exit 0
            pdir_s = Path(td) / 'proj_shutdown'
            pdir_s.mkdir()
            state_s = Path(td) / 'http-state-shutdown.json'
            proc_s = subprocess.Popen(
                [sys.executable, '-c', child_script, 'shutdown', str(pdir_s), str(state_s), str(t0)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                ready_s = proc_s.stdout.readline().strip()
                if not ready_s.startswith('READY '):
                    self.fail(f'shutdown child failed setup: ready={ready_s!r}, stderr={proc_s.stderr.read()!r}')
                with ws._open_verified_dir(pdir_s, wm.DIRECTORY, create=True) as (mdir_s, dfd_s):
                    with wm._file_lock(mdir_s / 'episodes.lock', dir_fd=dfd_s, leaf_name='episodes.lock'):
                        proc_s.stdin.write('GO\n')
                        proc_s.stdin.flush()
                        post_s = proc_s.stdout.readline().strip()
                        self.assertTrue(post_s.startswith('POST 200 '), f'Unexpected shutdown response: {post_s!r}')
                        time.sleep(0.8)
                _out_s, err_s = proc_s.communicate(timeout=10)
            finally:
                if proc_s.poll() is None:
                    proc_s.kill()
                    proc_s.communicate()
                for s in (proc_s.stdin, proc_s.stdout, proc_s.stderr):
                    if s is not None:
                        s.close()
            self.assertEqual(0, proc_s.returncode, f'Shutdown child exit={proc_s.returncode}, stderr={err_s!r}')
            self.assertEqual('', err_s.strip(), f'Unexpected shutdown stderr: {err_s!r}')
            raw_doc = json.loads((pdir_s / wm.DIRECTORY / wm.FILENAME).read_text(encoding='utf-8'))
            ep_s = next((e for e in raw_doc.get('entries', []) if e.get('episode_id') == 'ep-m1-shutdown'), None)
            self.assertIsNotNone(ep_s, f'Missing episode in raw episodes.json after normal shutdown: {raw_doc}')
            self.assertEqual(wm._iso_utc(t0 + 10), ep_s.get('t_dispatched'),
                             f'Normal server shutdown dropped pending t_dispatched: {ep_s}')

    def test_r10_pm2_folding_twice_is_idempotent_and_preserves_order_and_large_backlog(self):
        """PM-1 / M2 / M3: ordered fold across contended writes, idempotent double-folding (no double counting), and >256 backlog across kill -9."""
        import http_service, json, subprocess, sys, tempfile, threading, time, wake_metrics as wm, wake_status as ws
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r10-m2'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'M2 ordering pin',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        pid2 = self.create_project(admin, 'OtherProj')
        tid2 = f'{pid2}-r10-other'
        self.backend.state['tasks'][tid2] = {
            'id': tid2, 'project_id': pid2, 'title': 'Other project task',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'projects': [pid, pid2]}, token=admin).status)

        t0 = int(self.service._now()) - 30
        now_box = [float(t0)]
        self.service._now = lambda: now_box[0]
        self.service._expiry_now = lambda: now_box[0]

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / 'p1'
            pdir2 = Path(td) / 'p2'
            pdir.mkdir()
            pdir2.mkdir()
            dirs = {pid: pdir, pid2: pdir2}
            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, p: dirs.get(p, pdir)):
                acq1, acq2 = threading.Event(), threading.Event()
                rel1, rel2 = threading.Event(), threading.Event()
                errs = []

                def hold(target_dir, acq, rel):
                    try:
                        with ws._open_verified_dir(target_dir, wm.DIRECTORY, create=True) as (mdir, dfd):
                            with wm._file_lock(mdir / 'episodes.lock', dir_fd=dfd, leaf_name='episodes.lock'):
                                acq.set()
                                rel.wait(timeout=5.0)
                    except BaseException as exc:
                        errs.append(exc)

                t_other = threading.Thread(target=hold, args=(pdir2, acq2, rel2))
                t_main = threading.Thread(target=hold, args=(pdir, acq1, rel1))
                t_other.start()
                t_main.start()
                self.assertTrue(acq2.wait(timeout=5.0))
                self.assertTrue(acq1.wait(timeout=5.0))
                try:
                    self.assertIn(self.request('POST', f'/v1/projects/{pid2}/tasks/{tid2}/comments', {'text': 'busy'}, token=admin).status, (200, 201))
                    r1 = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments', {'text': 'wake up'}, token=admin)
                    self.assertIn(r1.status, (200, 201), r1.data)

                    rel1.set()
                    t_main.join(timeout=5.0)

                    now_box[0] = float(t0 + 5)
                    self.assertEqual(200, self.request('GET', '/v1/agents/me/next', token=w_tok).status)

                    now_box[0] = float(t0 + 10)
                    self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
                        'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                        'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                        'poll_seconds': 60, 'status': 'awake',
                        'last_wake_at': http_service.now_iso(t0 + 10),
                    }, token=w_tok).status)

                    now_box[0] = float(t0 + 15)
                    self.assertIn(self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments', {'text': 'working on it'}, token=w_tok).status, (200, 201))
                finally:
                    rel1.set()
                    rel2.set()
                    t_main.join(timeout=5.0)
                    t_other.join(timeout=5.0)

            self.assertEqual([], errs)
            # Fold twice (and a third time after resetting journal_offsets to 0!) -> must be 100% idempotent
            wm.fold_journal(pdir, pid)
            wm.fold_journal(pdir, pid)
            ep_path = pdir / wm.DIRECTORY / wm.FILENAME
            doc = json.loads(ep_path.read_text(encoding='utf-8'))
            doc['journal_offsets'] = {}
            ep_path.write_text(json.dumps(doc), encoding='utf-8')
            wm.fold_journal(pdir, pid)

            entries = wm.load_entries(pdir, pid)
            self.assertEqual(1, len(entries), f'Double-folding must not double count: {entries}')
            ep = entries[0]
            self.assertEqual('completed', ep['outcome'], f'Deferred record_event was overtaken: {ep}')
            self.assertEqual(wm._iso_utc(t0 + 5), ep['t_polled'])
            self.assertEqual(wm._iso_utc(t0 + 10), ep['t_dispatched'])
            self.assertEqual(wm._iso_utc(t0 + 15), ep['t_first_write'])
            self.assertEqual(15000, ep['latency_ms'])
            s = wm.summarize(entries)
            self.assertEqual((1, 1), (s['total_episodes'], s['completed_episodes']))

            # Part B: 260-event backlog (> r9's 256 cap) + abrupt death -> zero loss, exact order, idempotent re-fold
            repo_root = str(Path(__file__).resolve().parent.parent)
            count = 260
            pdir_b = Path(td) / 'p_backlog'
            pdir_b.mkdir()
            state_b = Path(td) / 'http-state-b.json'
            b_script = f"""
import os, sys
sys.path.insert(0, {repo_root!r})
from pathlib import Path
import http_auth, http_service

pdir = Path(sys.argv[1])
state_path = Path(sys.argv[2])
t0 = int(sys.argv[3])
count = int(sys.argv[4])

store = http_auth.Store(state_path)
http_auth.Service.bootstrap_superuser(store, 'admin', 'admin-pass-1234', 'Admin')
service = http_auth.Service(store)
service._now = lambda: float(t0)
service._expiry_now = lambda: float(t0)
admin_tok = service.login('admin', 'admin-pass-1234')['session_token']
admin_p = service.authenticate(admin_tok)
proj_res = service.create_project(admin_p, 'M3')
pid = proj_res['id'] if isinstance(proj_res, dict) and 'id' in proj_res else proj_res['project']['id']
created = service.create_agent(admin_p, name='WorkerM3', working_directory='/tmp/wm3', projects=[pid], role='worker')
w_aid = created['agent']['id']

handler = object.__new__(http_service.ApiHandler)
handler.service = service
handler.backend = http_service.InProcessBackend(service)
handler._wake_metrics_dir = lambda _p: pdir

for i in range(count):
    handler._wake_metrics_record_event(
        pid, f'{{pid}}-t{{i:03d}}', w_aid, 'assignment',
        t_event=http_service.now_iso(t0 + i), episode_id=f'ep-m3-{{i:03d}}',
    )
import wake_metrics as _wm
assert _wm.flush_best_effort(timeout=60.0), 'flush_best_effort timed out'
print(pid, flush=True)
os._exit(0)
"""
            with ws._open_verified_dir(pdir_b, wm.DIRECTORY, create=True) as (mdir_b, dfd_b):
                with wm._file_lock(mdir_b / 'episodes.lock', dir_fd=dfd_b, leaf_name='episodes.lock'):
                    res = subprocess.run(
                        [sys.executable, '-c', b_script, str(pdir_b), str(state_b), str(t0 - 500), str(count)],
                        capture_output=True, text=True, timeout=90,
                    )
                    self.assertEqual(0, res.returncode, f'Backlog child failed: stderr={res.stderr!r}')
                    pid_b = res.stdout.strip()
            wm.fold_journal(pdir_b, pid_b)
            wm.fold_journal(pdir_b, pid_b)
            entries_b = wm.load_entries(pdir_b, pid_b)
            self.assertEqual(count, len(entries_b), f'Expected all {count} backlog events, got {len(entries_b)}')
            self.assertEqual([f'ep-m3-{i:03d}' for i in range(count)], [e['episode_id'] for e in entries_b])

    def test_r10_pm3_close_post_under_2s_with_3_25s_lock_holder(self):
        """PM-1 / R8-1: close POST stays well under 2s with a 3.25s episodes.lock holder and lands via journal fold."""
        import http_service, tempfile, threading, time, wake_metrics as wm, wake_status as ws
        from unittest.mock import patch

        admin, pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r10-pm3'
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            t0 = int(self.service._now())
            self.service._now = lambda: float(t0 + 10)
            wm.record_event(pdir, project=pid, task=tid, agent_id=w_aid, event_kind='assignment', t_event=t0)
            wm.mark_polled(pdir, project=pid, agent_id=w_aid, tasks=[tid], t_polled=t0 + 5)

            acquired = threading.Event()
            holder_err = []

            def hold_325():
                try:
                    with ws._open_verified_dir(pdir, wm.DIRECTORY, create=True) as (mdir, dfd):
                        with wm._file_lock(mdir / 'episodes.lock', dir_fd=dfd, leaf_name='episodes.lock'):
                            acquired.set()
                            time.sleep(3.25)
                except BaseException as exc:
                    holder_err.append(exc)

            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, _p: pdir):
                t = threading.Thread(target=hold_325)
                t.start()
                self.assertTrue(acquired.wait(timeout=5.0))
                try:
                    start = time.monotonic()
                    resp = self.request('POST', '/v1/agents/me/wake-status', {
                        'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                        'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                        'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
                        'last_wake_at': http_service.now_iso(t0 + 10),
                    }, token=w_tok)
                    elapsed = time.monotonic() - start
                finally:
                    t.join(timeout=6.0)
            self.assertEqual([], holder_err)
            self.assertEqual(200, resp.status, resp.data)
            self.assertLess(elapsed, 2.0, f'window-closed POST took {elapsed:.3f}s (>= 2.0s deadline)')
            entries = wm.load_entries(pdir, pid)
            self.assertEqual(1, len(entries))
            self.assertEqual(wm._iso_utc(t0 + 10), entries[0]['t_dispatched'])

    def test_r10_pm4_torn_last_line_is_skipped_and_recorded_never_fatal(self):
        """PM-1: a torn last journal line is skipped and recorded (never fatal), idempotent on re-fold, and later appends still land."""
        import io, json, sys, tempfile, wake_metrics as wm
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            pid = 'p637torn'
            wm.record_event(pdir, project=pid, task=f'{pid}-t1', agent_id='agent_1',
                            event_kind='assignment', t_event='2026-12-04T01:00:00Z',
                            episode_id='ep-valid-1', journal=True)
            jpath = wm.journal_path(pdir)
            with open(jpath, 'ab') as fh:
                fh.write(b'\n{"op":"record_event","task":"torn-incomplete')

            buf = io.StringIO()
            with patch.object(sys, 'stderr', buf):
                r1 = wm.fold_journal(pdir, pid)
                r2 = wm.fold_journal(pdir, pid)
            self.assertEqual(1, r1['torn_lines'], f'First fold must record 1 torn line: {r1}')
            self.assertEqual(1, r2['torn_lines'], f'Second fold must stay at 1 torn line (idempotent): {r2}')
            self.assertIn('torn', buf.getvalue().lower())
            entries = wm.load_entries(pdir, pid)
            self.assertEqual(['ep-valid-1'], [e['episode_id'] for e in entries])
            raw_doc = json.loads((pdir / wm.DIRECTORY / wm.FILENAME).read_text(encoding='utf-8'))
            self.assertEqual(1, raw_doc.get('journal_torn_lines'))

            # A subsequent valid append AFTER the torn last line must not be corrupted by it
            wm.record_event(pdir, project=pid, task=f'{pid}-t2', agent_id='agent_1',
                            event_kind='assignment', t_event='2026-12-04T01:01:00Z',
                            episode_id='ep-valid-2', journal=True)
            r3 = wm.fold_journal(pdir, pid)
            self.assertEqual(1, r3['torn_lines'], f'Valid append after torn line must not add torn count: {r3}')
            entries_after = wm.load_entries(pdir, pid)
            self.assertEqual(['ep-valid-1', 'ep-valid-2'], [e['episode_id'] for e in entries_after])

    def test_r10_r1_key_rotation_in_middle_of_page_stays_awake(self):
        """PM-2 / R1: key rotation (issue replacement then revoke old: 1 -> 2 -> 1) overlapping GET /v1/agents stays awake."""
        from unittest.mock import patch

        admin, pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'role': 'worker'}, token=admin).status)
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake',
        }, token=w_tok).status)
        with self.service.store.lock:
            cids = [c['id'] for c in self.service._agent_credentials(self.service.state['agents'][w_aid])]
        for extra_cid in cids[:-1]:
            self.assertIn(self.request('POST', f'/v1/agents/{w_aid}/credentials/{extra_cid}/revoke', {}, token=admin).status, (200, 204))
        old_cid = cids[-1]

        orig_page = self.service.agent_page
        rotated = [False]

        def rotate_after_page(*args, **kwargs):
            result = orig_page(*args, **kwargs)
            if not rotated[0]:
                rotated[0] = True
                owner = self.service.authenticate(admin)
                self.service.issue_agent_credential(owner, w_aid, scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
                self.service.revoke_agent_credential(owner, w_aid, old_cid)
            return result

        with patch.object(self.service, 'agent_page', side_effect=rotate_after_page):
            resp = self.request('GET', '/v1/agents?limit=20', token=admin)
        self.assertEqual(200, resp.status, resp.data)
        self.assertTrue(rotated[0])
        card = next(item for item in resp.data['items'] if item['id'] == w_aid)
        self.assertEqual('awake', card['wake']['wake_state'],
                         f'Key rotation (1 -> 2 -> 1) overlapping roster page produced false alert: {card["wake"]}')
        self.assertIsNone(card['wake']['wake_reason'])


class WakePathR11HttpTests(ServerHarness):
    """r11 regression pins for codexrev r10 REQUEST CHANGES (01a23f7c: close-ack, wake-liveness, stop-rule best-effort metrics)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r11_close_ack_does_not_wait_on_slow_metrics_journal_sink(self):
        """r10-close-ack (MUST [CLOSE]): window-closed POST returns without waiting on a stalled metrics journal sink."""
        import http_service, tempfile, threading, time, wake_metrics as wm
        from unittest.mock import patch

        admin, pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r11-close'
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            t0 = int(self.service._now())
            self.service._now = lambda: float(t0 + 10)
            wm.record_event(pdir, project=pid, task=tid, agent_id=w_aid, event_kind='assignment', t_event=t0)
            wm.mark_polled(pdir, project=pid, agent_id=w_aid, tasks=[tid], t_polled=t0 + 5)

            orig_append = wm._append_journal_op
            release_gate = threading.Event()
            sink_entered = threading.Event()
            sink_done = threading.Event()

            def slow_append(project_dir, project_id, op_record):
                sink_entered.set()
                release_gate.wait(timeout=2.5)
                try:
                    return orig_append(project_dir, project_id, op_record)
                finally:
                    sink_done.set()

            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, _p: pdir), \
                 patch.object(wm, '_append_journal_op', side_effect=slow_append):
                try:
                    start = time.monotonic()
                    resp = self.request('POST', '/v1/agents/me/wake-status', {
                        'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                        'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                        'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
                        'last_wake_at': http_service.now_iso(t0 + 10),
                    }, token=w_tok)
                    elapsed = time.monotonic() - start
                    self.assertEqual(200, resp.status, resp.data)
                    self.assertFalse(
                        sink_done.is_set(),
                        f'window-closed POST waited {elapsed:.3f}s for stalled metrics journal sink to finish',
                    )
                    self.assertLess(elapsed, 2.0, f'window-closed POST waited {elapsed:.3f}s on slow metrics journal sink')
                finally:
                    release_gate.set()
                if hasattr(wm, 'flush_best_effort'):
                    self.assertTrue(wm.flush_best_effort(timeout=6.0))
                self.assertTrue(sink_entered.is_set())

            entries = wm.load_entries(pdir, pid)
            self.assertEqual(1, len(entries))
            self.assertEqual(wm._iso_utc(t0 + 10), entries[0]['t_dispatched'])

    def test_r11_wake_liveness_single_decision_per_key_across_clock_advance(self):
        """r10-wake-liveness (MUST [WAKE]): advancing _raw_now mid-card never produces working=false alongside wake_state=awake."""
        from unittest.mock import patch

        admin, pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'role': 'worker'}, token=admin).status)
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake',
        }, token=w_tok).status)

        base_ts = float(int(self.service._now()))
        base_raw = base_ts
        with self.service.store.lock:
            creds = self.service._agent_credentials(self.service.state['agents'][w_aid])
            keep = creds[-1]
            for extra in creds[:-1]:
                self.service.state['credentials'].pop(extra['id'], None)
                self.service.state['credential_tokens'].pop(extra.get('token_hash'), None)
            keep['revoked'] = False
            keep.pop('revoked_at', None)
            keep['expires_at'] = base_ts + 3600
            keep['agent_written_raw'] = base_raw
            keep['agent_issued_raw'] = base_raw
            keep['agent_raw_expires_at'] = base_raw + 10.0
            self.service.store.save()

        self.service._now = lambda: base_ts
        self.service._expiry_now = lambda: base_ts

        # Simulate raw clock advancing past agent_raw_expires_at after call k of _credential_live
        # (k=1 advances right after first liveness decision; k=2 advances between snapshot & card display on r10).
        for trigger_call in (1, 2):
            raw_box = [base_raw + 5.0]
            self.service._raw_now = lambda: raw_box[0]
            orig_live = self.service._credential_live
            target_calls = [0]

            def live_advancing_clock(credential, moment=None, **kwargs):
                res = orig_live(credential, moment, **kwargs)
                if isinstance(credential, dict) and credential.get('agent_id') == w_aid:
                    target_calls[0] += 1
                    if target_calls[0] >= trigger_call:
                        raw_box[0] = base_raw + 20.0
                return res

            with patch.object(self.service, '_credential_live', side_effect=live_advancing_clock):
                resp = self.request('GET', '/v1/agents?limit=20', token=admin)
            self.assertEqual(200, resp.status, resp.data)
            card = next(item for item in resp.data['items'] if item['id'] == w_aid)
            self.assertEqual(1, len(card['credentials']))
            cred_working = card['credentials'][0]['working']
            wake_state = card['wake']['wake_state']
            # Card display and wake evaluation MUST agree on the single liveness decision
            if cred_working:
                self.assertEqual('awake', wake_state, f'trigger={trigger_call}: card working=True but wake={card["wake"]}')
            else:
                self.assertEqual('not-awake', wake_state, f'trigger={trigger_call}: card working=False but wake={card["wake"]}')
                self.assertEqual('no-working-credential', card['wake']['wake_reason'])

        # Next GET (now unambiguously expired at base_raw + 20.0) says working=False AND no-working-credential
        resp2 = self.request('GET', '/v1/agents?limit=20', token=admin)
        self.assertEqual(200, resp2.status, resp2.data)
        card2 = next(item for item in resp2.data['items'] if item['id'] == w_aid)
        self.assertFalse(card2['credentials'][0]['working'])
        self.assertEqual('not-awake', card2['wake']['wake_state'])
        self.assertEqual('no-working-credential', card2['wake']['wake_reason'])

    def test_r11_best_effort_drop_counter_and_large_poll_batch_split(self):
        """r10-stop-rule-metrics: 50-task poll splits cleanly without dropping, and every loss path increments visible dropped_events."""
        import http_service, io, sys, tempfile, threading, wake_metrics as wm
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        wm.clear_drop_counts(pid) if hasattr(wm, 'clear_drop_counts') else None
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            t0 = int(self.service._now()) - 60
            # 1. 50 long task IDs (> 5,100 bytes as one JSON line) must split at byte boundary and stamp t_polled
            long_tasks = [f'{pid}-task-{"a" * 65}-{i:03d}' for i in range(50)]
            wm.record_event(pdir, project=pid, task=long_tasks[-1], agent_id=w_aid,
                            event_kind='assignment', t_event=t0, episode_id='ep-r11-50', journal=True)
            wm.mark_polled(pdir, project=pid, agent_id=w_aid, tasks=long_tasks, t_polled=t0 + 10, journal=True)
            entries = wm.load_entries(pdir, pid)
            self.assertEqual(1, len(entries))
            self.assertEqual(wm._iso_utc(t0 + 10), entries[0]['t_polled'],
                             f'50-ID poll batch must split cleanly without being dropped as torn: {entries}')

            # 2. Induce every documented loss path and verify dropped_events / dropped_by_reason on BOTH endpoints
            jpath = wm.journal_path(pdir)
            # (a) Oversize line in journal (> MAX_JOURNAL_LINE_BYTES)
            with open(jpath, 'ab') as fh:
                fh.write(b'\n{"op":"mark_polled","pad":"' + (b'x' * (wm.MAX_JOURNAL_LINE_BYTES + 200)) + b'"}\n')
            # (b) Torn trailing line
            with open(jpath, 'ab') as fh:
                fh.write(b'\n{"op":"record_event","task":"torn-tail')
            buf = io.StringIO()
            with patch.object(sys, 'stderr', buf):
                wm.fold_journal(pdir, pid)
            # (c) Replaced / truncated journal file (shorter than recorded offset)
            with open(jpath, 'wb') as fh:
                fh.write(b'')
            with patch.object(sys, 'stderr', buf):
                wm.fold_journal(pdir, pid)

            # (d) Append failure via HTTP wrapper
            tid = f'{pid}-r11-drop'
            self.backend.state['tasks'][tid] = {
                'id': tid, 'project_id': pid, 'title': 'Drop counter pin',
                'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
            }
            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, _p: pdir), \
                 patch.object(sys, 'stderr', buf), \
                 patch.object(wm, '_append_journal_op', side_effect=OSError('simulated disk full')):
                self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/comments', {'text': 'ping'}, token=admin)
                if hasattr(wm, 'flush_best_effort'):
                    wm.flush_best_effort(timeout=5.0)

            # (e) Best-effort queue overflow
            gate = threading.Event()
            started = threading.Event()

            def block_worker():
                started.set()
                gate.wait(timeout=5.0)

            try:
                if hasattr(wm, 'dispatch_best_effort'):
                    with patch.object(sys, 'stderr', buf):
                        wm.dispatch_best_effort(pid, block_worker)
                        self.assertTrue(started.wait(timeout=5.0))
                        with patch.object(wm, 'BEST_EFFORT_QUEUE_MAX', 2):
                            wm.dispatch_best_effort(pid, lambda: None)
                            wm.dispatch_best_effort(pid, lambda: None)
                            wm.dispatch_best_effort(pid, lambda: None)  # triggers queue-full drop
            finally:
                gate.set()
                if hasattr(wm, 'flush_best_effort'):
                    wm.flush_best_effort(timeout=5.0)

            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, _p: pdir):
                proj_m = self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=admin)
                agent_m = self.request('GET', f'/v1/agents/{w_aid}/wake-metrics', token=admin)
            self.assertEqual(200, proj_m.status, proj_m.data)
            self.assertEqual(200, agent_m.status, agent_m.data)
            for label, data in (('project', proj_m.data), ('agent', agent_m.data)):
                self.assertEqual('best-effort', data.get('delivery_mode'), f'{label}: {data}')
                by_r = data.get('dropped_by_reason') or {}
                for reason in ('oversize-line', 'torn-line', 'file-replaced', 'append-failed', 'queue-full'):
                    self.assertGreaterEqual(by_r.get(reason, 0), 1, f'{label} missing {reason} drop: {data}')
                self.assertEqual(sum(by_r.values()), data.get('dropped_events'), f'{label} sum mismatch: {data}')

    def test_r11_opus_must1_windows_seek_then_write_append_loses_nothing(self):
        """Opus MUST-1 (J6w emulation): concurrent appenders under Windows CRT _O_APPEND seek-then-write semantics lose nothing."""
        import os, tempfile, threading, time, wake_metrics as wm
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            t0 = int(self.service._now()) - 30
            tracked_fds = set()
            fds_lock = threading.Lock()
            orig_open = os.open
            orig_write = os.write
            orig_close = os.close
            orig_fsync = os.fsync

            def win_crt_open(path, flags, mode=0o777, *args, **kwargs):
                is_journal = 'journal-' in str(path) and bool(flags & os.O_APPEND)
                if is_journal:
                    # Strip kernel O_APPEND so write position comes from our non-atomic lseek+sleep+write below.
                    flags = flags & ~os.O_APPEND
                fd = orig_open(path, flags, mode, *args, **kwargs)
                if is_journal:
                    with fds_lock:
                        tracked_fds.add(fd)
                return fd

            def win_crt_write(fd, data):
                with fds_lock:
                    emulate = fd in tracked_fds
                if emulate:
                    os.lseek(fd, 0, os.SEEK_END)
                    time.sleep(0.0005)  # 0.5 ms seek-to-write gap matching Opus J6w emulation
                return orig_write(fd, data)

            def win_crt_fsync(fd):
                with fds_lock:
                    emulate = fd in tracked_fds
                if emulate:
                    return None
                return orig_fsync(fd)

            def win_crt_close(fd):
                with fds_lock:
                    tracked_fds.discard(fd)
                return orig_close(fd)

            n_threads = 4
            per_thread = 40
            total_expected = n_threads * per_thread
            barrier = threading.Barrier(n_threads)
            errors = []

            def worker(tid_idx):
                try:
                    barrier.wait(timeout=5.0)
                    for j in range(per_thread):
                        wm.record_event(
                            pdir, project='p-j6w', task=f't-{tid_idx}-{j}', agent_id='agent-j6w',
                            event_kind='assignment', t_event=t0, episode_id=f'ep-j6w-{tid_idx}-{j}',
                            journal=True,
                        )
                except BaseException as exc:
                    errors.append(exc)

            with patch.object(os, 'open', side_effect=win_crt_open), \
                 patch.object(os, 'write', side_effect=win_crt_write), \
                 patch.object(os, 'fsync', side_effect=win_crt_fsync), \
                 patch.object(os, 'close', side_effect=win_crt_close):
                threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=30.0)
                    self.assertFalse(th.is_alive(), 'J6w worker thread hung')

            self.assertEqual([], errors, f'J6w workers raised errors: {errors}')
            res = wm.fold_journal(pdir, 'p-j6w')
            self.assertEqual(0, res['torn_lines'], f'J6w concurrent appends produced torn lines: {res}')
            entries = wm.load_entries(pdir, 'p-j6w')
            got_ids = {e['episode_id'] for e in entries}
            self.assertEqual(
                total_expected, len(got_ids),
                f'Windows CRT seek-then-write emulation lost events: folded {len(got_ids)}/{total_expected}',
            )

    def test_r11_opus_n1_poll_next_does_not_wait_on_slow_metrics_fsync(self):
        """Opus N-1(b): GET /v1/agents/me/next never blocks on journal os.fsync across projects."""
        import http_service, os, tempfile, threading, time, wake_metrics as wm
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r11-poll'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Poll latency pin',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            t0 = int(self.service._now()) - 10
            wm.record_event(pdir, project=pid, task=tid, agent_id=w_aid, event_kind='assignment', t_event=t0)

            orig_open = os.open
            orig_close = os.close
            orig_fsync = os.fsync
            journal_fds = set()
            fsync_calls = [0]
            release_gate = threading.Event()
            fsync_done = threading.Event()

            def track_open(path, flags, *args, **kwargs):
                fd = orig_open(path, flags, *args, **kwargs)
                if 'journal-' in str(path):
                    journal_fds.add(fd)
                return fd

            def track_close(fd):
                journal_fds.discard(fd)
                return orig_close(fd)

            def slow_journal_fsync(fd):
                if fd in journal_fds:
                    fsync_calls[0] += 1
                    release_gate.wait(timeout=2.5)
                    try:
                        return orig_fsync(fd)
                    finally:
                        fsync_done.set()
                return orig_fsync(fd)

            with patch.object(http_service.ApiHandler, '_wake_metrics_dir', lambda _self, _p: pdir), \
                 patch.object(os, 'open', side_effect=track_open), \
                 patch.object(os, 'close', side_effect=track_close), \
                 patch.object(os, 'fsync', side_effect=slow_journal_fsync):
                try:
                    start = time.monotonic()
                    resp = self.request('GET', '/v1/agents/me/next', token=w_tok)
                    elapsed = time.monotonic() - start
                    self.assertEqual(200, resp.status, resp.data)
                    self.assertFalse(
                        fsync_done.is_set(),
                        f'/v1/agents/me/next waited {elapsed:.3f}s for stalled metrics journal fsync to finish',
                    )
                    self.assertLess(elapsed, 2.0, f'/v1/agents/me/next waited {elapsed:.3f}s on metrics journal fsync')
                finally:
                    release_gate.set()
                if hasattr(wm, 'flush_best_effort'):
                    self.assertTrue(wm.flush_best_effort(timeout=6.0))

            self.assertGreaterEqual(fsync_calls[0], 1)
            entries = wm.load_entries(pdir, pid)
            self.assertEqual(1, len(entries))
            self.assertIsNotNone(entries[0]['t_polled'])


if __name__ == '__main__':
    unittest.main()
