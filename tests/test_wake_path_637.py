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
            self.service._agent_activity.pop(w_aid, None)
        rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        rec['updated_at'] = old_iso
        sidecar_path.write_text(json.dumps(rec) + '\n', encoding='utf-8')
        wstore._cache.clear()
        rg_hb = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        self.assertEqual('not-awake', rg_hb.data['wake']['wake_state'])
        self.assertEqual('heartbeat-missing', rg_hb.data['wake']['wake_reason'])

    def test_r19_buffered_activity_stamp_keeps_lanes_and_coordinator_wait_awake(self):
        """Q3b pin (kittrial-5bb.637 r19): a fresh buffered activity stamp with an old stored
        last_seen_at shows as seen/awake on /lanes (http_service.py:13496) and coordinator wait
        (http_service.py:3581), matching GET /v1/agents/{aid}."""
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-t-buffered'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Held task with buffered activity',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        old_iso = (datetime.fromtimestamp(self.service._now(), timezone.utc) - timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        # First auth flushes initial last_seen_at; second auth within ACTIVITY_CADENCE buffers in _agent_activity
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status',
                                           self._wake_payload(status='awake', reason=None, last_wake_at=None),
                                           token=w_tok).status)
        self.assertEqual(200, self.request('GET', '/v1/agents/me', token=w_tok).status)
        wstore = self.service.__dict__['_wake_status_store']
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        rec['updated_at'] = old_iso
        sidecar_path.write_text(json.dumps(rec) + '\n', encoding='utf-8')
        wstore._cache.clear()
        with self.service.store.lock:
            self.assertIn(w_aid, self.service._agent_activity)
            self.service.state['agents'][w_aid]['last_seen_at'] = old_iso

        # GET /v1/agents/{w_aid} reads _agent_last_seen -> awake
        rg = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        self.assertEqual(200, rg.status, rg.data)
        self.assertEqual('awake', rg.data['wake']['wake_state'])

        # GET /v1/projects/{pid}/lanes (http_service.py:13496 _wake_agent_snapshots) -> awake
        rl = self.request('GET', f'/v1/projects/{pid}/lanes', token=admin)
        self.assertEqual(200, rl.status, rl.data)
        lanes_by_actor = {row['actor']: row for row in rl.data['items']}
        self.assertIn(w_actor, lanes_by_actor)
        self.assertIsNot(True, lanes_by_actor[w_actor].get('agent_not_awake'),
                         f'Buffered activity stamp must keep /lanes awake: {lanes_by_actor[w_actor]}')

        # GET /v1/agents/me/wait?form=coordinator (http_service.py:3581) -> awake
        cw = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw.status, cw.data)
        self.assertEqual([], cw.data['triggers'].get('agent-not-awake') or [],
                         f'Buffered activity stamp must keep coordinator wait awake: {cw.data["triggers"]}')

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
        import tempfile, os, wake_status as ws
        from unittest.mock import patch
        real_write = os.write
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s = ws.WakeStatusStore(root)
            s.write('a', self._payload())
            # Partial os.write (half buffer per call) MUST loop and publish complete valid JSON
            with patch.object(os, 'write', side_effect=lambda fd, b: real_write(fd, b[:max(1, len(b) // 2)])):
                s.write('a', self._payload(watching=False))
            rec = ws.WakeStatusStore(root).read('a')
            self.assertIsNotNone(rec)
            self.assertFalse(rec['watching'])
            # Zero-byte os.write MUST fail cleanly, discard temp file, and keep previous valid sidecar intact
            with patch.object(os, 'write', return_value=0):
                with self.assertRaises(OSError):
                    s.write('a', self._payload(watching=True))
            self.assertFalse(ws.WakeStatusStore(root).read('a')['watching'])
            self.assertEqual([], list((root / ws.DIRECTORY).glob('*.tmp')))

    def test_m8_no_fcntl_concurrent_writers_preserve_all_events(self):
        import os, tempfile, sys, subprocess, types, wake_status as ws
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
                self.assertEqual([], list(other_cwd.iterdir()), 'No lock marker may be created in process cwd')
                self.assertEqual([], list((root / ws.DIRECTORY).glob('*.excl')))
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

            # 3. Crash release: child holds lock and calls os._exit(0); parent immediately reacquires.
            root2 = root / 'p2_dir'
            root2.mkdir()
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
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
        import tempfile, os, stat as stat_mod, wake_status as ws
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
            except OSError as exc:
                self.skipTest(f'symlink creation not permitted in this environment: {exc}')
            s = ws.WakeStatusStore(store_dir)
            with self.assertRaises(OSError):
                s.write('a', self._payload())
            # Outside directory permissions MUST NOT be modified!
            self.assertEqual(before_mode, stat_mod.S_IMODE(os.stat(outside).st_mode))
            self.assertIsNone(s.read('a'))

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
            _notes_waking=lambda p, **kw: [], _fold_notes=lambda *a: None,
            _fold_owner_replies=lambda *a: None, _wait_notes=lambda: (), WAIT_TIMEOUT_MAX=60,
        )
        ctx = SimpleNamespace(principal=None)
        for projects in (['p'], ['p', 'q']):
            with self.subTest(projects=projects):
                handler._wait_eligible = lambda cap, _ps=projects: set(_ps)
                view = http_service.ApiHandler._coordinator_pass(handler, ctx, {'id': 'a', 'projects': projects}, 15, False, None)
                self.assertEqual([], view['items'])
        # Missing a REQUIRED group MUST still raise KeyError
        broken = dict(base_view, triggers={k: v for k, v in base_triggers.items() if k != 'awaiting-review'})
        handler_bad = SimpleNamespace(
            backend=SimpleNamespace(coordinator_wait=lambda *a, **kw: dict(broken)),
            service=handler.service, _notes_waking=lambda p, **kw: [], _fold_notes=lambda *a: None,
            _fold_owner_replies=lambda *a: None, _wait_eligible=lambda cap: {'p', 'q'},
            _wait_notes=lambda: (), WAIT_TIMEOUT_MAX=60,
        )
        with self.assertRaises(KeyError):
            http_service.ApiHandler._coordinator_pass(handler_bad, ctx, {'id': 'a', 'projects': ['p', 'q']}, 15, False, None)

    def test_s3_throttled_status_skips_disk_writes(self):
        _, _pid, (_, _, w_tok), _, _, _ = self._setup_project_and_agents()
        body = {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake', 'last_wake_at': '2026-12-01T10:05:00Z',
        }
        r1 = self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok)
        r2 = self.request('POST', '/v1/agents/me/wake-status', body, token=w_tok)
        self.assertEqual([200, 200], [r1.status, r2.status])
        self.assertEqual([True, False], [r1.data['wrote'], r2.data['wrote']])


class WakePathR3Tests(ServerHarness):
    """r3 regression tests for codexrev r2 REQUEST CHANGES 01a239c1-9212."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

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
        import os, subprocess, sys, tempfile, wake_status as ws
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real_root = base / 'real-root'
            real_root.mkdir(mode=0o700)
            link_root = base / 'link-root'
            try:
                os.symlink(real_root, link_root)
            except (OSError, NotImplementedError):
                self.skipTest('os.symlink unavailable')
            # K8: symlinked parent root must be refused on wake_status
            payload = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }
            with self.assertRaises(OSError):
                ws.WakeStatusStore(link_root).write('agent_k8', payload)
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
        import errno, os, sys, tempfile, types, wake_status as ws
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Part 1: Simulate Windows mandatory byte-range lock on byte 0 of a brand-new 0-byte
            # lock file held by another process while a second process enters _agent_file_lock.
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
            payload = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 60, 'status': 'awake',
            }
            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(os, 'open', tracking_open), \
                 patch.object(os, 'write', mandatory_lock_write), \
                 patch.dict(sys.modules, {'fcntl': None, 'msvcrt': fake_msvcrt}):
                rec, wrote = ws.WakeStatusStore(root).write('agent_win', payload)
            self.assertTrue(wrote)
            self.assertEqual('agent_win', rec['agent_id'])
            self.assertEqual(3, lock_attempts['n'], 'msvcrt path must retry LK_NBLCK without writing to lock file')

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

    def test_r8_item2_sidecar_writer_dir_handle_lifetime_and_real_windows_rename_refusal(self):
        """Item 2(b)&(c): sidecar writer holds non-delete Windows dir handles with non-zero access (H4); real Windows blocks rename/delete."""
        import ctypes, os, tempfile, wake_status as ws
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

            payload = {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 60, 'status': 'awake',
            }
            with patch.object(ws, '_SUPPORTS_DIR_FD', False), \
                 patch.object(ws, 'Path', orig_path_cls), \
                 patch.object(ws.os, 'name', 'nt'), \
                 patch.object(ctypes, 'WinDLL', create=True, return_value=api), \
                 patch.object(ws, '_write_all', spy_write):
                ws.WakeStatusStore(root).write('agent_h4', payload)

            self.assertEqual(1, len(seen), 'Sidecar writer must perform write inside held Windows dir handles')
            opened_n, closed_n, opened_rows = seen[0]
            self.assertEqual(2, opened_n, 'Both parent and wake-status handles must be open during write (H4)')
            self.assertEqual(0, closed_n, 'Neither Windows dir handle may close before write completes (H4)')
            for _path, access, sharing in opened_rows:
                self.assertNotEqual(0, access, 'CreateFileW must request non-zero access (FILE_LIST_DIRECTORY) so ShareAccess is enforced')
                self.assertEqual(0, sharing & 0x4, f'Windows dir handle must omit FILE_SHARE_DELETE (0x4), got {sharing}')
            self.assertEqual(2, len(api.closed), 'Both Windows dir handles must close after write exits')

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
        raw_box[0] = base_raw + 20.0
        resp2 = self.request('GET', '/v1/agents?limit=20', token=admin)
        self.assertEqual(200, resp2.status, resp2.data)
        card2 = next(item for item in resp2.data['items'] if item['id'] == w_aid)
        self.assertFalse(card2['credentials'][0]['working'])
        self.assertEqual('not-awake', card2['wake']['wake_state'])
        self.assertEqual('no-working-credential', card2['wake']['wake_reason'])


class WakePathR12HttpTests(ServerHarness):
    """r12 fail-first pins for PM decision 01a241b4 (drop wake-metrics journal/routes, no 500 on refused thread start, single liveness decision across whole card)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r12_a_close_and_poll_do_no_metrics_io_lookup_or_thread_start(self):
        """PM decision (a): close POST and /me/next poll do zero metrics directory lookups, zero metrics I/O, and start zero threads; wake-metrics routes are removed (404)."""
        import admin as admin_mod, http_service, tempfile, threading
        from unittest.mock import patch

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r12-nom'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'No metrics I/O pin',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            native_pdir = root / 'projects' / pid
            native_pdir.mkdir(parents=True)
            orig_is_dir = Path.is_dir
            orig_proj_dir = admin_mod.project_dir
            orig_start = threading.Thread.start
            lookup_hits = []
            proj_dir_hits = []
            started_threads = []

            def spy_proj_dir(r, name):
                proj_dir_hits.append(str(name))
                return orig_proj_dir(r, name)

            def spy_is_dir(path_self):
                if path_self == native_pdir:
                    lookup_hits.append(str(path_self))
                return orig_is_dir(path_self)

            def spy_start(th_self):
                started_threads.append(getattr(th_self, 'name', ''))
                return orig_start(th_self)

            orig_backend_root = getattr(self.backend, 'root', None)
            self.backend.root = str(root)
            try:
                with patch.object(http_service, 'EndpointBackend', type(self.backend)), \
                     patch.object(admin_mod, 'project_dir', side_effect=spy_proj_dir), \
                     patch.object(Path, 'is_dir', spy_is_dir), \
                     patch.object(threading.Thread, 'start', spy_start):
                    r_poll = self.request('GET', '/v1/agents/me/next', token=w_tok)
                    self.assertEqual(200, r_poll.status, r_poll.data)
                    r_close = self.request('POST', '/v1/agents/me/wake-status', {
                        'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                        'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                        'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
                        'last_wake_at': http_service.now_iso(self.service._now()),
                    }, token=w_tok)
                    self.assertEqual(200, r_close.status, r_close.data)
                    r_pm = self.request('GET', f'/v1/projects/{pid}/wake-metrics', token=admin)
                    r_am = self.request('GET', f'/v1/agents/{w_aid}/wake-metrics', token=admin)
            finally:
                if orig_backend_root is None:
                    delattr(self.backend, 'root')
                else:
                    self.backend.root = orig_backend_root

            self.assertEqual([], proj_dir_hits, f'Close/poll/metrics routes must not call admin.project_dir: {proj_dir_hits}')
            self.assertEqual([], lookup_hits, f'Close/poll/metrics routes must not look up project dir: {lookup_hits}')
            metrics_threads = [n for n in started_threads if 'metrics' in n or 'wake' in n]
            self.assertEqual([], metrics_threads, f'Close/poll must start zero metrics threads: {started_threads}')
            self.assertFalse((native_pdir / '.wake-metrics').exists(), 'No .wake-metrics directory may be created')
            self.assertEqual(404, r_pm.status, f'Project wake-metrics route must be removed (404): {r_pm.status}')
            self.assertEqual(404, r_am.status, f'Agent wake-metrics route must be removed (404): {r_am.status}')

    def test_r12_b_refused_worker_start_keeps_close_and_poll_200(self):
        """PM decision (b) / r11-worker-start: refused background Thread.start keeps both /me/next poll and window-closed POST 200."""
        import http_service, threading
        from unittest.mock import patch

        _admin, pid, (_w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        tid = f'{pid}-r12-b'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Refused worker start pin',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        orig_start = threading.Thread.start

        def refuse_worker_start(th_self):
            name = getattr(th_self, 'name', '')
            if name == 'wake-metrics-best-effort' or 'metrics' in name:
                raise RuntimeError("can't start new thread")
            return orig_start(th_self)

        with patch.object(threading.Thread, 'start', refuse_worker_start):
            r_poll = self.request('GET', '/v1/agents/me/next', token=w_tok)
            self.assertEqual(200, r_poll.status, r_poll.data)
            r_close = self.request('POST', '/v1/agents/me/wake-status', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 60, 'status': 'not-awake', 'reason': 'window-closed',
                'last_wake_at': http_service.now_iso(self.service._now()),
            }, token=w_tok)
            self.assertEqual(200, r_close.status, r_close.data)
            self.assertTrue(r_close.data.get('wrote'))

    def test_r12_c_one_decision_per_key_whole_card_scopes_and_scopes_differ_at_expiry_boundary(self):
        """PM decision (c) / r11-one-decision-per-key: legacy and current agents take exactly ONE _credential_live decision per key across credentials, wake, scopes, and scopes_differ."""
        from unittest.mock import patch

        admin, pid, (w_aid, _w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'role': 'worker'}, token=admin).status)
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 60, 'status': 'awake',
        }, token=w_tok).status)

        r_ag2 = self.request('POST', '/v1/agents', {
            'name': 'r12-current-diff', 'role': 'worker', 'projects': [pid],
            'scopes': ['read', 'tasks'],
        }, token=admin)
        self.assertEqual(201, r_ag2.status, r_ag2.data)
        c_aid = r_ag2.data['agent']['id']
        r_c2 = self.request('POST', f'/v1/agents/{c_aid}/credentials', {
            'label': 'narrow', 'scopes': ['read'],
        }, token=admin)
        self.assertEqual(201, r_c2.status, r_c2.data)

        base_ts = float(int(self.service._now()))
        base_raw = base_ts
        with self.service.store.lock:
            w_agent = self.service.state['agents'][w_aid]
            w_agent.pop('scopes', None)
            w_agent.pop('scopes_source', None)
            w_creds = self.service._agent_credentials(w_agent)
            w_keep = w_creds[-1]
            for extra in w_creds[:-1]:
                self.service.state['credentials'].pop(extra['id'], None)
                self.service.state['credential_tokens'].pop(extra.get('token_hash'), None)
            w_keep['revoked'] = False
            w_keep.pop('revoked_at', None)
            w_keep['expires_at'] = base_ts + 3600
            w_keep['agent_written_raw'] = base_raw
            w_keep['agent_issued_raw'] = base_raw
            w_keep['agent_raw_expires_at'] = base_raw + 0.001
            expected_legacy_scopes = list(w_keep['scopes'])

            c_creds = self.service._agent_credentials(self.service.state['agents'][c_aid])
            self.assertEqual(2, len(c_creds))
            for cc in c_creds:
                cc['revoked'] = False
                cc.pop('revoked_at', None)
                cc['expires_at'] = base_ts + 3600
                cc['agent_written_raw'] = base_raw
                cc['agent_issued_raw'] = base_raw
                cc['agent_raw_expires_at'] = base_raw + 0.001
            self.service.store.save()

        self.service._now = lambda: base_ts
        self.service._expiry_now = lambda: base_ts
        in_page = [False]
        page_raw_reads = [0]

        def drifting_raw_now():
            if not in_page[0]:
                return base_raw
            page_raw_reads[0] += 1
            return base_raw if page_raw_reads[0] == 1 else base_raw + 0.002

        self.service._raw_now = drifting_raw_now

        orig_page = self.service.agent_page

        def tracked_page(*args, **kwargs):
            in_page[0] = True
            page_raw_reads[0] = 0
            try:
                return orig_page(*args, **kwargs)
            finally:
                in_page[0] = False

        orig_live = self.service._credential_live
        per_key_decisions = {}

        def counting_live(credential, moment=None, **kwargs):
            if isinstance(credential, dict) and credential.get('agent_id') in (w_aid, c_aid):
                cid = credential['id']
                per_key_decisions[cid] = per_key_decisions.get(cid, 0) + 1
            return orig_live(credential, moment, **kwargs)

        with patch.object(self.service, 'agent_page', side_effect=tracked_page), \
             patch.object(self.service, '_credential_live', side_effect=counting_live):
            resp = self.request('GET', '/v1/agents?limit=50', token=admin)
        self.assertEqual(200, resp.status, resp.data)

        self.assertEqual(1, per_key_decisions.get(w_keep['id']),
                         f'Legacy agent key must be judged once, got {per_key_decisions}')
        for cc in c_creds:
            self.assertEqual(1, per_key_decisions.get(cc['id']),
                             f'Current agent key {cc["id"]} must be judged once, got {per_key_decisions}')

        w_card = next(item for item in resp.data['items'] if item['id'] == w_aid)
        self.assertTrue(w_card['credentials'][0]['working'])
        self.assertEqual('awake', w_card['wake']['wake_state'])
        self.assertEqual('inferred', w_card['scopes_source'], f'Legacy card scopes drifted across boundary: {w_card}')
        self.assertEqual(set(expected_legacy_scopes), set(w_card['scopes'] or ()),
                         f'Legacy card scopes drifted across boundary: {w_card}')

        c_card = next(item for item in resp.data['items'] if item['id'] == c_aid)
        self.assertTrue(all(c['working'] for c in c_card['credentials']))
        self.assertEqual(2, len(c_card['scopes_differ']),
                         f'Current card scopes_differ drifted across boundary: {c_card}')


class WakePathR13HttpTests(ServerHarness):
    """Fail-first pins for kittrial-5bb.637 r13 (r12-ci-500-legacy-inference)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_r13_legacy_agent_expired_wider_credential_returns_200_with_single_decision(self):
        """A legacy agent whose only wider credential has expired gets 200 and no scope from it,
        even when agent_scopes is wrapped with its public 2-arg (agent, moment=None) signature,
        while still evaluating _credential_live once per key across the card."""
        from unittest.mock import patch

        admin, pid, _, _, _, _ = self._setup_project_and_agents()
        r_ag = self.request('POST', '/v1/agents', {
            'name': 'r13-legacy-only-wider', 'projects': [pid], 'scopes': ['read', 'tasks'],
        }, token=admin)
        self.assertEqual(201, r_ag.status, r_ag.data)
        aid = r_ag.data['agent']['id']
        wider_cid = r_ag.data['credential']['id']

        with self.service.store.lock:
            agent = self.service.state['agents'][aid]
            agent.pop('scopes', None)
            agent.pop('scopes_source', None)
            cred = self.service.state['credentials'][wider_cid]
            cred['expires_at'] = 0
            cred.pop('issued_raw', None)
            cred.pop('agent_raw_expires_at', None)
            self.service.store.save()

        real_scopes = self.service.agent_scopes
        scoped_calls = []

        def two_arg_scopes(ag, moment=None):
            scoped_calls.append(moment)
            return real_scopes(ag, moment=moment)

        orig_live = self.service._credential_live
        per_key = {}

        def counting_live(credential, moment=None, **kwargs):
            if isinstance(credential, dict) and credential.get('agent_id') == aid:
                cid = credential['id']
                per_key[cid] = per_key.get(cid, 0) + 1
            return orig_live(credential, moment, **kwargs)

        with patch.object(self.service, '_expiry_now', return_value=0), \
             patch.object(self.service, '_now', return_value=100), \
             patch.object(self.service, 'agent_scopes', side_effect=two_arg_scopes), \
             patch.object(self.service, '_credential_live', side_effect=counting_live):
            resp = self.request('GET', f'/v1/agents/{aid}', token=admin)
            page = self.request('GET', '/v1/agents?unconfirmed=true&limit=50', token=admin)

        self.assertEqual(200, resp.status, resp.data)
        self.assertIsNone(resp.data['scopes'])
        self.assertEqual('unknown', resp.data['scopes_source'])
        self.assertEqual([], resp.data['scopes_differ'])
        self.assertFalse(resp.data['credentials'][0]['working'])
        self.assertEqual(200, page.status, page.data)
        self.assertTrue(any(item['id'] == aid for item in page.data['items']))
        # Once for GET /v1/agents/{aid}, once for GET /v1/agents?unconfirmed=1 (never doubled per card).
        self.assertEqual(2, per_key.get(wider_cid), f'Expected 1 decision per request, got {per_key}')
        self.assertGreaterEqual(len(scoped_calls), 2)

    def test_r14_coordinator_wait_single_read_no_extra_lanes_call_and_canonical_wake_enrichment(self):
        """kittrial-5bb.637 r14: coordinator wait makes ONE backend read (zero extra _all_project_lanes calls)
        and work._enrich_coordinator_lanes_wake folds NOT AWAKE into the canonical wait projection."""
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import patch
        import waiting
        import wake_status
        import work

        admin, pid, (_w_aid, w_actor, w_tok), _, (c_aid, _c_actor, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)
        tid = f'{pid}-r14-held'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Held task',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        r_ws = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': False, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 30, 'status': 'not-awake', 'reason': 'watch-off',
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)

        # 1. HTTP coordinator wait must NOT call _all_project_lanes (zero second backend read)
        with patch.object(self.backend, 'lanes_read', wraps=self.backend.lanes_read) as lanes_spy:
            res = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual(1, lanes_spy.call_count, 'Coordinator wait must read lanes only inside its single coordinator_wait call')
        na = res.data['triggers'].get('agent-not-awake') or []
        self.assertEqual([w_actor], [r['actor'] for r in na])
        self.assertEqual('watch-off', na[0]['reason'])

        # 2. Canonical work._enrich_coordinator_lanes_wake folds NOT AWAKE into coordinator_view inside the single read
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wake_status.WakeStatusStore(root)
            now = time.time()
            store.write('ag-bridge', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': False, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'not-awake', 'reason': 'window-closed',
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }, now=now)
            auth_state = {
                'agents': {
                    'ag-bridge': {'id': 'ag-bridge', 'enabled': True, 'last_seen_at': None},
                    'ag-cli': {'id': 'ag-cli', 'enabled': True, 'last_seen_at': None},
                },
                'credentials': {
                    'c1': {'id': 'c1', 'agent_id': 'ag-bridge', 'revoked': False, 'expires_at': now + 3600},
                },
            }
            board = {'items': [
                {'lane': 'bridge-lane', 'actor': 'ag-bridge', 'held': [{'task': 'p-1', 'whose_move': 'holder'}]},
                {'lane': 'cli-lane', 'actor': 'ag-cli', 'held': [{'task': 'p-2', 'whose_move': 'holder'}]},
            ]}
            enriched = work._enrich_coordinator_lanes_wake(board, auth_state, root)
            view = waiting.coordinator_view([], enriched)
            na_rows = view['triggers']['agent-not-awake']
            self.assertEqual(1, len(na_rows))
            self.assertEqual('ag-bridge', na_rows[0]['actor'])
            self.assertEqual('window-closed', na_rows[0]['reason'])

    def test_r15_credential_live_and_wake_context_unit(self):
        """kittrial-5bb.637 r15 (non-bd CI pin): http_authority.credential_live matches
        http_auth._credential_live on raw deadline (W3), monotone floor (P2i), 366-day cap,
        and fail-closed clocks; work._enrich_coordinator_lanes_wake honors wake_context
        (last_write_at, now, raw_now) for P2/P2b/P2i/W3."""
        import tempfile
        from pathlib import Path
        import http_authority
        import wake_status
        import work

        base = 1_800_000_000.0
        # W3: stored expires_at +1h, agent_raw_expires_at -60s -> dead on raw clock
        raw_dead = {
            'id': 'c-w3', 'agent_id': 'ag-1', 'revoked': False,
            'expires_at': base + 3600, 'agent_raw_expires_at': base - 60,
        }
        self.assertFalse(http_authority.credential_live(raw_dead, base, base))
        # Alive before raw deadline
        raw_alive = dict(raw_dead, agent_raw_expires_at=base + 60)
        self.assertTrue(http_authority.credential_live(raw_alive, base, base))
        # Fail closed if raw_now missing/non-finite when agent_raw_expires_at present
        self.assertFalse(http_authority.credential_live(raw_alive, base, None))
        self.assertFalse(http_authority.credential_live(raw_alive, base, float('nan')))
        self.assertFalse(http_authority.credential_live(raw_alive, True, base))
        # P2i: monotone floor (now = base + 7200) past stored expires_at (+3600) while raw_now = base
        self.assertFalse(http_authority.credential_live(raw_alive, base + 7200, base))
        # 366-day cap enforced on monotone clock
        capped = {
            'id': 'c-cap', 'agent_id': 'ag-1', 'revoked': False,
            'agent_written_raw': base, 'expires_at': base + 400 * 86400,
            'agent_raw_expires_at': base + 400 * 86400,
        }
        self.assertFalse(http_authority.credential_live(capped, base + 367 * 86400, base))

        # work._enrich_coordinator_lanes_wake with wake_context (P2 / P2b / P2i / W3)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wake_status.WakeStatusStore(root)
            wake_iso = datetime.fromtimestamp(base - 20 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            write_after_iso = datetime.fromtimestamp(base - 5 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            write_before_iso = datetime.fromtimestamp(base - 30 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': wake_iso, 'last_wake_fp': 'deadbeef01234567', 'last_tool_at': None,
            }, now=base)
            board = {'items': [{'lane': 'ag-1', 'actor': 'ag-1', 'held': [{'task': 'p-1', 'whose_move': 'holder'}]}]}
            auth_alive = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': wake_iso}},
                'credentials': {'c1': raw_alive},
            }
            # P2: last_write_at after last_wake_at -> awake (no agent_not_awake)
            out_p2 = work._enrich_coordinator_lanes_wake(
                board, auth_alive, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {'ag-1': write_after_iso}},
            )
            self.assertFalse(out_p2['items'][0].get('agent_not_awake'))
            # P2b: last_write_at before last_wake_at -> copilot-no-response
            out_p2b = work._enrich_coordinator_lanes_wake(
                board, auth_alive, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {'ag-1': write_before_iso}},
            )
            self.assertIs(True, out_p2b['items'][0].get('agent_not_awake'))
            self.assertEqual('copilot-no-response', out_p2b['items'][0].get('wake_reason'))
            # P2i: monotone floor ahead of expires_at -> no-working-credential
            out_p2i = work._enrich_coordinator_lanes_wake(
                board, auth_alive, root,
                wake_context={'now': base + 7200, 'raw_now': base, 'last_write_at': {'ag-1': write_after_iso}},
            )
            self.assertIs(True, out_p2i['items'][0].get('agent_not_awake'))
            self.assertEqual('no-working-credential', out_p2i['items'][0].get('wake_reason'))
            # W3: raw deadline passed while stored expires_at is +1h -> no-working-credential
            auth_w3 = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': wake_iso}},
                'credentials': {'c1': raw_dead},
            }
            out_w3 = work._enrich_coordinator_lanes_wake(
                board, auth_w3, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {'ag-1': write_after_iso}},
            )
            self.assertIs(True, out_w3['items'][0].get('agent_not_awake'))
            self.assertEqual('no-working-credential', out_w3['items'][0].get('wake_reason'))
            # R16 (Opus R15-S1): without wake_context (CLI wait), skip rule 6 (copilot-no-response)
            # while keeping rules 1-5 (keys, explicit Bridge reasons, heartbeat-missing)
            now_wall = time.time()
            wake_wall_iso = datetime.fromtimestamp(now_wall - 20 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            seen_wall_iso = datetime.fromtimestamp(now_wall, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': wake_wall_iso, 'last_wake_fp': 'deadbeef01234567', 'last_tool_at': None,
            }, now=now_wall)
            auth_cli_live = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': seen_wall_iso}},
                'credentials': {'c1': {
                    'id': 'c-cli-live', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': now_wall + 3600, 'agent_raw_expires_at': now_wall + 3600,
                }},
            }
            out_cli_p2 = work._enrich_coordinator_lanes_wake(board, auth_cli_live, root, wake_context=None)
            self.assertFalse(out_cli_p2['items'][0].get('agent_not_awake'))
            # Rules 1-5 still fire without wake_context: W3 expired raw key (using real time.time())
            auth_cli_dead = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': seen_wall_iso}},
                'credentials': {'c1': {
                    'id': 'c-cli-dead', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': now_wall + 3600, 'agent_raw_expires_at': now_wall - 60,
                }},
            }
            out_cli_key = work._enrich_coordinator_lanes_wake(board, auth_cli_dead, root, wake_context=None)
            self.assertIs(True, out_cli_key['items'][0].get('agent_not_awake'))
            self.assertEqual('no-working-credential', out_cli_key['items'][0].get('wake_reason'))
            # Heartbeat-missing (Rule 5) still fires without wake_context
            stale_iso = datetime.fromtimestamp(now_wall - 30 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': stale_iso, 'last_wake_fp': 'deadbeef01234567', 'last_tool_at': None,
            }, now=now_wall - 30 * 60)
            auth_cli_stale = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': stale_iso}},
                'credentials': {'c1': {
                    'id': 'c-cli-live', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': now_wall + 3600, 'agent_raw_expires_at': now_wall + 3600,
                }},
            }
            out_cli_hb = work._enrich_coordinator_lanes_wake(board, auth_cli_stale, root, wake_context=None)
            self.assertIs(True, out_cli_hb['items'][0].get('agent_not_awake'))
            self.assertEqual('heartbeat-missing', out_cli_hb['items'][0].get('wake_reason'))


import test_coordinator_grant_real as _native_grant


def _only_local_tests(cls):
    for base in cls.__mro__[1:]:
        for name in base.__dict__:
            if name.startswith('test_') and name not in cls.__dict__:
                setattr(cls, name, None)
    return cls


@_only_local_tests
class WakePathR15NativeCoordinatorWaitTests(_native_grant.RealStackTests):
    """kittrial-5bb.637 r15 shipped native real-bd pins (Opus P2, P2b, P2i, W3) on EndpointBackend."""

    def _make_bridge_worker(self, name='Kestrel', *, wake_ago_sec=20 * 60):
        self.assertEqual(200, self.grant().status)
        made = self.request('POST', '/v1/agents', {
            'name': name, 'working_directory': '/home/x/' + name.lower(), 'projects': ['pp'],
        }, token=self.tokens['alex'])
        self.assertEqual(201, made.status, made.data)
        w_tok = made.data['credential']['secret']
        w_cid = made.data['credential']['id']
        w_aid = made.data['agent']['id']
        w_actor = made.data['agent']['actor']
        task = self.new('r15 native wake task ' + name)
        self.tokens[name] = w_tok
        self.assertEqual(200, self.claim(name, task).status)
        wake_iso = datetime.fromtimestamp(self.service._now() - wake_ago_sec, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        r_ws = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 30, 'status': 'awake', 'reason': None,
            'last_wake_at': wake_iso, 'last_wake_fp': 'deadbeef01234567', 'last_tool_at': None,
        }, token=w_tok)
        self.assertEqual(200, r_ws.status, r_ws.data)
        return w_tok, w_cid, w_aid, w_actor, task, wake_iso

    def _coord_wait_one_read(self):
        from unittest import mock
        with mock.patch.object(self.backend, '_endpoint', wraps=self.backend._endpoint) as read:
            res = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=self.agent)
        self.assertEqual(200, res.status, res.data)
        self.assertEqual(1, read.call_count, 'Coordinator wait must make ONE endpoint read')
        return res.data

    def test_r15_p2_http_write_suppresses_copilot_no_response_on_production_backend(self):
        """Opus P2 / W1-native: Bridge worker claims & comments over HTTP (in-memory last_write_at,
        no Bridge last_tool_at) -> coordinator wait lists NO agent-not-awake (matches agents page)."""
        w_tok, _cid, w_aid, w_actor, task, _wake_iso = self._make_bridge_worker('KestrelP2')
        c = self.request('POST', f'{self.tasks}/{task}/comments', {'text': 'CLI/curl progress update'}, token=w_tok)
        self.assertEqual(201, c.status, c.data)
        self.assertIn(w_aid, self.service.__dict__.get('_agent_last_write_at') or {})
        data = self._coord_wait_one_read()
        na = [r for r in (data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual([], na, f'HTTP writer must not be falsely listed agent-not-awake: {na}')
        # Parity with agents page
        ag = self.request('GET', f'/v1/agents/{w_aid}', token=self.tokens['alex'])
        self.assertEqual(200, ag.status, ag.data)
        self.assertEqual('awake', (ag.data.get('wake') or {}).get('wake_state'))

    def test_r15_p2b_no_write_after_wake_lists_copilot_no_response(self):
        """Opus P2b: Bridge worker woke 20m ago with last_write_at older than last_wake_at (and no
        Bridge last_tool_at) -> coordinator wait lists agent-not-awake copilot-no-response."""
        _tok, _cid, w_aid, w_actor, _task, _wake_iso = self._make_bridge_worker('KestrelP2b')
        old_write = datetime.fromtimestamp(self.service._now() - 40 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.service.__dict__.setdefault('_agent_last_write_at', {})[w_aid] = old_write
        data = self._coord_wait_one_read()
        na = [r for r in (data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual(1, len(na), data['triggers'])
        self.assertEqual('copilot-no-response', na[0].get('reason'))

    def test_r15_p2i_monotone_floor_expired_credential_listed_no_working_credential(self):
        """Opus P2i: monotone expiry floor ahead of stored expires_at (raw clock still before it) ->
        service refuses key with 401 and coordinator wait lists agent-not-awake no-working-credential."""
        w_tok, w_cid, w_aid, w_actor, _task, _wake_iso = self._make_bridge_worker('KestrelP2i', wake_ago_sec=60)
        raw_now = self.service._raw_now()
        with self.service.store.lock:
            cred = self.service.state['credentials'][w_cid]
            cred['expires_at'] = raw_now + 3600
            cred['agent_raw_expires_at'] = raw_now + 3600
            self.service.store.save()
        orig_expiry_now = self.service._expiry_now
        self.service._expiry_now = lambda: raw_now + 7200
        try:
            # Service rejects the key with 401 on the monotone floor
            self.assertEqual(401, self.request('GET', '/v1/agents/me', token=w_tok).status)
            data = self._coord_wait_one_read()
            na = [r for r in (data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
            self.assertEqual(1, len(na), data['triggers'])
            self.assertEqual('no-working-credential', na[0].get('reason'))
        finally:
            self.service._expiry_now = orig_expiry_now

    def test_r15_w3_raw_deadline_expired_credential_listed_no_working_credential(self):
        """Opus W3: agent_raw_expires_at passed 60s ago while stored expires_at is +1h ahead ->
        service refuses key with 401, agents page says not-awake/no-working-credential, and
        coordinator wait lists agent-not-awake no-working-credential."""
        w_tok, w_cid, w_aid, w_actor, _task, _wake_iso = self._make_bridge_worker('KestrelW3', wake_ago_sec=60)
        raw_now = self.service._raw_now()
        with self.service.store.lock:
            cred = self.service.state['credentials'][w_cid]
            cred['expires_at'] = raw_now + 3600
            cred['agent_raw_expires_at'] = raw_now - 60
            self.service.store.save()
        # Service rejects key with 401 and agents page reports not-awake / no-working-credential
        self.assertEqual(401, self.request('GET', '/v1/agents/me', token=w_tok).status)
        ag = self.request('GET', f'/v1/agents/{w_aid}', token=self.tokens['alex'])
        self.assertEqual(200, ag.status, ag.data)
        self.assertEqual('not-awake', (ag.data.get('wake') or {}).get('wake_state'))
        self.assertEqual('no-working-credential', (ag.data.get('wake') or {}).get('wake_reason'))
        data = self._coord_wait_one_read()
        na = [r for r in (data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual(1, len(na), data['triggers'])
        self.assertEqual('no-working-credential', na[0].get('reason'))

    def test_r16_cli_wait_without_wake_context_equals_http_on_p2_and_keeps_explicit_reasons(self):
        """Opus R15-S1: CLI coordinator wait (without wake_context) equals HTTP coordinator wait
        on P2 (a curl/HTTP writer after its wake) instead of falsely firing rule 6, while still
        reporting explicit Bridge reasons (e.g. watch-off) and keeping ONE endpoint read per wait."""
        from http_auth import authority_request
        from http_authority import CAP_COORDINATE

        w_tok, _cid, w_aid, w_actor, task, _wake_iso = self._make_bridge_worker('KestrelR16')
        c = self.request('POST', f'{self.tasks}/{task}/comments', {'text': 'CLI/curl progress update'}, token=w_tok)
        self.assertEqual(201, c.status, c.data)
        self.assertIn(w_aid, self.service.__dict__.get('_agent_last_write_at') or {})

        http_data = self._coord_wait_one_read()
        cli_data = self.backend._checked(self.backend._endpoint(
            'wait', 'pp', self.agent_actor, ['--coordinator', '--idle-minutes', '15'],
            authority=authority_request(self.service.authenticate(self.agent), 'pp', CAP_COORDINATE,
                                        now=self.service._expiry_now())), reading=True)
        self.assertEqual([], [r for r in (http_data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor])
        self.assertEqual(http_data['triggers'], cli_data['triggers'])
        self.assertEqual(http_data['fingerprint'], cli_data['fingerprint'])

        # Explicit Bridge reason (Rule 2/3) STILL fires on CLI wait without wake_context
        r_off = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': False, 'on_work': 'submit', 'max_wakes_per_hour': 6,
            'poll_seconds': 30, 'status': 'not-awake', 'reason': 'watch-off',
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok)
        self.assertEqual(200, r_off.status, r_off.data)
        http_off = self._coord_wait_one_read()
        cli_off = self.backend._checked(self.backend._endpoint(
            'wait', 'pp', self.agent_actor, ['--coordinator', '--idle-minutes', '15'],
            authority=authority_request(self.service.authenticate(self.agent), 'pp', CAP_COORDINATE,
                                        now=self.service._expiry_now())), reading=True)
        cli_na = [r for r in (cli_off['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual(1, len(cli_na), cli_off['triggers'])
        self.assertEqual('watch-off', cli_na[0].get('reason'))
        self.assertEqual(http_off['triggers'], cli_off['triggers'])
        self.assertEqual(http_off['fingerprint'], cli_off['fingerprint'])


try:
    import endpoint as _r20_endpoint
except ImportError:  # endpoint imports fcntl (POSIX-only)
    _r20_endpoint = None


class WakePathR20EndpointHeartbeatTests(unittest.TestCase):
    """kittrial-5bb.637 r20 R19-01 pins: EndpointBackend carries server-observed _agent_last_seen
    into the canonical wait fold, while standalone/SSH endpoint ignores forged wake_context/last_seen_at."""

    def test_r20_r19_01_endpoint_handoff_and_fold_unit(self):
        """Cross-platform pin: EndpointBackend.coordinator_wait passes _agent_last_seen in wake_context
        and work._enrich_coordinator_lanes_wake honours it over stale persisted last_seen_at."""
        import tempfile
        from unittest import mock
        import http_service
        import wake_status
        import work

        base = 1_800_000_000.0
        old_iso = datetime.fromtimestamp(base - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        fresh_iso = datetime.fromtimestamp(base - 10, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        # 1. EndpointBackend.coordinator_wait carries _agent_last_seen in wake_context['last_seen_at']
        class _FakeStore:
            lock = threading.Lock()
            path = Path('/tmp/unused-state.json')
            lock_path = Path('/tmp/unused-state.lock')

        class _FakeService:
            store = _FakeStore()
            credential_ttl = 30 * 86400

            def __init__(self):
                self.state = {
                    'users': {'u1': {'id': 'u1', 'disabled': False}},
                    'memberships': {'pp': {'u1': 'owner'}},
                    'agents': {
                        'ag-1': {'id': 'ag-1', 'owner': 'u1', 'enabled': True, 'projects': ['pp'], 'last_seen_at': old_iso},
                    },
                }
                self._agent_last_write_at = {}
                self._agent_activity = {'ag-1': object()}

            def _expiry_now(self):
                return base

            def _raw_now(self):
                return base

            def _now(self):
                return base

            def _agent_last_seen(self, rec):
                return fresh_iso if rec.get('id') == 'ag-1' else rec.get('last_seen_at')

            def bind_actor(self, principal, _arg):
                return principal.actor

        svc = _FakeService()
        backend = object.__new__(http_service.EndpointBackend)
        backend.service = svc
        captured = {}

        def _fake_endpoint(action, project, actor, args, **kwargs):
            captured['extra'] = kwargs.get('extra')
            return {'returncode': 0, 'stdout': json.dumps({'form': 'coordinator', 'triggers': {}, 'items': []}), 'stderr': ''}

        principal = type('P', (), {
            'user_id': 'u1', 'via': 'credential', 'credential_id': 'c1',
            'session_hash': None, 'actor': 'coord-1',
        })()
        with mock.patch.object(backend, '_endpoint', side_effect=_fake_endpoint):
            backend.coordinator_wait('pp', principal, 15)

        wk = (captured.get('extra') or {}).get('wake_context') or {}
        self.assertIsInstance(wk.get('last_seen_at'), dict,
                              f'EndpointBackend.coordinator_wait must carry last_seen_at in wake_context: {wk}')
        self.assertEqual(fresh_iso, wk['last_seen_at'].get('ag-1'))

        # 2. work._enrich_coordinator_lanes_wake folds wake_context['last_seen_at'] over stale persisted last_seen_at
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wake_status.WakeStatusStore(root)
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }, now=base - 15 * 60)
            board = {'items': [{'lane': 'ag-1', 'actor': 'ag-1', 'held': [{'task': 'pp-1', 'whose_move': 'holder'}]}]}
            auth_stale = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': old_iso}},
                'credentials': {'c1': {
                    'id': 'c1', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': base + 3600, 'agent_raw_expires_at': base + 3600,
                }},
            }
            # Without last_seen_at in wake_context -> heartbeat-missing
            out_stale = work._enrich_coordinator_lanes_wake(
                board, auth_stale, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {}},
            )
            self.assertIs(True, out_stale['items'][0].get('agent_not_awake'))
            self.assertEqual('heartbeat-missing', out_stale['items'][0].get('wake_reason'))

            # With server-observed last_seen_at in wake_context -> awake
            out_fresh = work._enrich_coordinator_lanes_wake(
                board, auth_stale, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': {'ag-1': fresh_iso}},
            )
            self.assertFalse(out_fresh['items'][0].get('agent_not_awake'),
                             f'Buffered server last_seen_at must keep canonical fold awake: {out_fresh}')

            # Non-parseable last_seen_at falls back cleanly to persisted state
            out_bad = work._enrich_coordinator_lanes_wake(
                board, auth_stale, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': {'ag-1': 'not-a-date'}},
            )
            self.assertIs(True, out_bad['items'][0].get('agent_not_awake'))
            self.assertEqual('heartbeat-missing', out_bad['items'][0].get('wake_reason'))

    @unittest.skipIf(_r20_endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_r20_r19_01_endpoint_backend_buffered_last_seen_and_standalone_forged_ignored(self):
        """R19-01 end-to-end pin on real EndpointBackend + real endpoint.py subprocess:
        1. Buffered activity stamp with old persisted last_seen_at reads awake on EndpointBackend
           coordinator wait (matching owner detail and /lanes).
        2. Standalone/SSH endpoint (no --authority-store) ignores forged wake_context/last_seen_at
           and still reports heartbeat-missing."""
        import os
        import shutil
        import stat as stat_mod
        import subprocess
        import sys
        import http_service
        import test_http_review_fixes as _r20_fixes

        kit_dir = Path(__file__).resolve().parents[1]
        root_holder = {}

        class _EndpointHarness(_r20_fixes.Harness):
            def make_backend(h):
                root = h.tmp / 'canonical'
                (root / 'projects' / 'pp' / '.beads').mkdir(parents=True, exist_ok=True)
                (root / 'projects' / 'pp' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
                (root / 'deployment.private.json').write_text(
                    json.dumps({'password': 'x', 'operators': []}), encoding='utf-8')
                (root / 'bin').mkdir(parents=True, exist_ok=True)
                tasks_file = root / 'stub_tasks.json'
                tasks_file.write_text('[]\n', encoding='utf-8')
                bd_script = root / 'bin' / 'bd'
                bd_script.write_text(
                    f'#!{sys.executable}\n'
                    'import json, sys\n'
                    'from pathlib import Path\n'
                    f'rows = json.loads(Path({str(tasks_file)!r}).read_text(encoding="utf-8"))\n'
                    'argv = sys.argv[1:]\n'
                    'if "export" in argv:\n'
                    '    for r in rows:\n'
                    '        print(json.dumps(r))\n'
                    'elif "list" in argv:\n'
                    '    print(json.dumps(rows))\n'
                    'else:\n'
                    '    print("{}")\n',
                    encoding='utf-8',
                )
                os.chmod(str(bd_script), stat_mod.S_IRWXU)
                root_holder['root'] = root
                root_holder['tasks_file'] = tasks_file
                return http_service.EndpointBackend(
                    sys.executable, str(kit_dir / 'endpoint.py'), str(root), service=h.service,
                )

        h = _EndpointHarness(methodName='runTest')
        h.setUp()
        self.addCleanup(h.tearDown)

        admin = h.admin_token()
        reg = h.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'R20Endpoint'}, token=admin)
        self.assertEqual(201, reg.status, reg.data)

        rw = h.request('POST', '/v1/agents', {
            'name': 'r20-worker', 'role': 'worker', 'projects': ['pp'],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=admin)
        self.assertEqual(201, rw.status, rw.data)
        w_aid = rw.data['agent']['id']
        w_actor = rw.data['agent']['actor']
        w_tok = rw.data['credential']['secret']

        rc = h.request('POST', '/v1/agents', {
            'name': 'r20-coord', 'role': 'worker', 'projects': ['pp'],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=admin)
        self.assertEqual(201, rc.status, rc.data)
        c_aid = rc.data['agent']['id']
        c_tok = rc.data['credential']['secret']
        self.assertEqual(200, h.request('PUT', f'/v1/projects/pp/agents/{c_aid}/coordinator', {}, token=admin).status)

        now_s = h.service._now()
        old_iso = datetime.fromtimestamp(now_s - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        fresh_iso = datetime.fromtimestamp(now_s, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        root_holder['tasks_file'].write_text(json.dumps([{
            'id': 'pp-r20-held', 'title': 'Held by r20-worker', 'issue_type': 'task',
            'status': 'in_progress', 'assignee': w_actor, 'labels': [], 'comments': [],
            'created_by': 'admin', 'created_at': old_iso, 'updated_at': old_iso,
        }]) + '\n', encoding='utf-8')

        # 1. Worker posts awake status (initial auth flushes last_used & last_seen_at to disk)
        self.assertEqual(200, h.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 12,
            'poll_seconds': 20, 'status': 'awake', 'reason': None,
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok).status)

        # Age sidecar updated_at and persisted last_seen_at (in memory AND on disk) to 15 min ago
        sidecar_path = h.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        sc_rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        sc_rec['updated_at'] = old_iso
        sidecar_path.write_text(json.dumps(sc_rec) + '\n', encoding='utf-8')
        h.service.__dict__['_wake_status_store']._cache.clear()
        with h.service.store.lock:
            h.service.state['agents'][w_aid]['last_seen_at'] = old_iso
            disk_state = json.loads(h.service.store.path.read_text(encoding='utf-8'))
            disk_state['agents'][w_aid]['last_seen_at'] = old_iso
            h.service.store.path.write_text(json.dumps(disk_state), encoding='utf-8')
            h.service.store.unsaved_since = None

        # Second auth within ACTIVITY_CADENCE buffers fresh last_seen in _agent_activity without saving disk
        self.assertEqual(200, h.request('GET', '/v1/agents/me', token=w_tok).status)
        with h.service.store.lock:
            self.assertIn(w_aid, h.service._agent_activity)
            self.assertIsNone(h.service.store.unsaved_since)
        persisted_after = json.loads(h.service.store.path.read_text(encoding='utf-8'))
        self.assertEqual(old_iso, persisted_after['agents'][w_aid]['last_seen_at'])

        # Owner detail and HTTP /lanes read awake
        rg = h.request('GET', f'/v1/agents/{w_aid}', token=admin)
        self.assertEqual(200, rg.status, rg.data)
        self.assertEqual('awake', rg.data['wake']['wake_state'])
        rl = h.request('GET', '/v1/projects/pp/lanes', token=admin)
        self.assertEqual(200, rl.status, rl.data)
        lanes_by_actor = {row['actor']: row for row in rl.data['items']}
        self.assertIn(w_actor, lanes_by_actor)
        self.assertIsNot(True, lanes_by_actor[w_actor].get('agent_not_awake'))

        # EndpointBackend coordinator wait MUST also read awake (fails on r19 6e4daf2b!)
        cw = h.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw.status, cw.data)
        na = [r for r in (cw.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual([], na,
                         f'EndpointBackend coordinator wait must honour buffered _agent_last_seen: {cw.data["triggers"]}')

        # 2. Standalone / SSH endpoint (no --authority-store) MUST ignore forged wake_context / last_seen_at
        root = root_holder['root']
        shutil.copyfile(str(h.service.store.path), str(root / 'http-state.json'))
        (root / 'wake-status').mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(sidecar_path), str(root / 'wake-status' / f'{w_aid}.json'))
        forged_req = {
            'project': 'pp',
            'actor': 'ssh-operator',
            'action': 'wait',
            'args': ['--coordinator', '--idle-minutes', '15'],
            'attachments': {},
            'lanes_scope': 'all',
            'last_seen_at': {w_aid: fresh_iso},
            'wake_context': {
                'now': now_s,
                'raw_now': now_s,
                'last_write_at': {w_aid: fresh_iso},
                'last_seen_at': {w_aid: fresh_iso},
            },
        }
        proc = subprocess.run(
            [sys.executable, str(kit_dir / 'endpoint.py'), '--root', str(root)],
            input=json.dumps(forged_req), text=True, encoding='utf-8',
            capture_output=True, timeout=30,
        )
        self.assertEqual(0, proc.returncode, f'stderr={proc.stderr!r}')
        reply = json.loads(proc.stdout)
        self.assertEqual(0, reply.get('returncode'), reply)
        standalone_view = json.loads(reply['stdout'])
        standalone_na = [
            r for r in (standalone_view['triggers'].get('agent-not-awake') or [])
            if r.get('actor') == w_actor
        ]
        self.assertEqual(1, len(standalone_na),
                         f'Standalone endpoint must ignore forged last_seen_at: {standalone_view["triggers"]}')
        self.assertEqual('heartbeat-missing', standalone_na[0].get('reason'))


class WakePathR20FutureToolTimeTests(ServerHarness):
    """kittrial-5bb.637 r20 R19-02 / kittrial-5bb.650.6 pins: future last_tool_at (> server now)
    is IGNORED and recorded as absent (None), never clamped to now, at both write and evaluate."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents
    _wake_payload = WakePathProjectionTests._wake_payload

    def test_r20_r19_02_future_last_tool_at_ignored_at_write_and_views_fire_copilot_no_response(self):
        """Far-future (2099) and +10 min last_tool_at with older last_wake_at:
        - POST /me/wake-status returns HTTP 200 and records last_tool_at=None (never clamped to now);
        - owner (list & detail), project-agent (list & detail), lanes, and coordinator wait all report
          not-awake / copilot-no-response;
        - a valid past last_tool_at (last_wake_at <= last_tool_at <= now) keeps awake across restart."""
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _, c_tok), _ = self._setup_project_and_agents()
        po_uid = self.create_account(admin, 'po-r20-ft', 'PoR20Ft!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{po_uid}',
                                           {'role': 'owner'}, token=admin).status)
        po_tok, _, _ = self.login('po-r20-ft', 'PoR20Ft!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator',
                                           {}, token=admin).status)

        tid = f'{pid}-r20-ft-act'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Actionable task for R19-02',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }

        now_s = self.service._now()
        old_wake = datetime.fromtimestamp(now_s - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        plus_10m = datetime.fromtimestamp(now_s + 10 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        far_future = '2099-01-01T00:00:00Z'
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'

        for label, future_ts in (('far-future-2099', far_future), ('plus-10m', plus_10m)):
            with self.subTest(case=label):
                rp = self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
                    status='awake', reason=None, last_wake_at=old_wake, last_tool_at=future_ts,
                ), token=w_tok)
                self.assertEqual(200, rp.status, rp.data)
                self.assertIsNone(
                    (rp.data.get('wake_status') or {}).get('last_tool_at'),
                    f'{label}: future last_tool_at must be recorded as None, not stored or clamped: {rp.data}',
                )
                disk_rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
                self.assertIsNone(disk_rec.get('last_tool_at'), f'{label}: on-disk sidecar must store last_tool_at=None')

                # Simulate server restart: in-memory _agent_last_write_at is empty
                self.service.__dict__.pop('_agent_last_write_at', None)

                # Owner list & detail
                ol = self.request('GET', '/v1/agents?limit=20', token=admin)
                self.assertEqual(200, ol.status, ol.data)
                ol_item = next(a for a in ol.data['items'] if a['id'] == w_aid)
                self.assertEqual(('not-awake', 'copilot-no-response'),
                                 (ol_item['wake']['wake_state'], ol_item['wake']['wake_reason']))

                od = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
                self.assertEqual(200, od.status, od.data)
                self.assertEqual(('not-awake', 'copilot-no-response'),
                                 (od.data['wake']['wake_state'], od.data['wake']['wake_reason']))

                # Project-agent list & detail
                pl = self.request('GET', f'/v1/projects/{pid}/agents', token=po_tok)
                self.assertEqual(200, pl.status, pl.data)
                pl_item = next(a for a in pl.data['items'] if a['id'] == w_aid)
                self.assertEqual(('not-awake', 'copilot-no-response'),
                                 (pl_item['wake_state'], pl_item['wake_reason']))

                pd = self.request('GET', f'/v1/projects/{pid}/agents/{w_aid}', token=po_tok)
                self.assertEqual(200, pd.status, pd.data)
                self.assertEqual(('not-awake', 'copilot-no-response'),
                                 (pd.data['agent']['wake_state'], pd.data['agent']['wake_reason']))

                # Lanes
                rl = self.request('GET', f'/v1/projects/{pid}/lanes', token=po_tok)
                self.assertEqual(200, rl.status, rl.data)
                lane = next(row for row in rl.data['items'] if row['actor'] == w_actor)
                self.assertIs(True, lane.get('agent_not_awake'))
                self.assertEqual('copilot-no-response', lane.get('wake_reason'))

                # Coordinator wait
                cw = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
                self.assertEqual(200, cw.status, cw.data)
                na = [r for r in (cw.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
                self.assertEqual(1, len(na), cw.data['triggers'])
                self.assertEqual('copilot-no-response', na[0].get('reason'))

        # Valid past last_tool_at (last_wake_at <= last_tool_at <= now) keeps awake across restart
        past_tool = datetime.fromtimestamp(now_s - 5 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        rp_ok = self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
            status='awake', reason=None, last_wake_at=old_wake, last_tool_at=past_tool,
        ), token=w_tok)
        self.assertEqual(200, rp_ok.status, rp_ok.data)
        self.assertEqual(past_tool, (rp_ok.data.get('wake_status') or {}).get('last_tool_at'))
        self.service.__dict__.pop('_agent_last_write_at', None)

        od_ok = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
        self.assertEqual('awake', od_ok.data['wake']['wake_state'])
        pl_ok = self.request('GET', f'/v1/projects/{pid}/agents', token=po_tok)
        pl_ok_item = next(a for a in pl_ok.data['items'] if a['id'] == w_aid)
        self.assertEqual('awake', pl_ok_item['wake_state'])
        rl_ok = self.request('GET', f'/v1/projects/{pid}/lanes', token=po_tok)
        lane_ok = next(row for row in rl_ok.data['items'] if row['actor'] == w_actor)
        self.assertIsNot(True, lane_ok.get('agent_not_awake'))

    def test_r20_r19_02_preexisting_future_last_tool_at_ignored_at_evaluate_and_views(self):
        """Defense-in-depth at wake_status.evaluate(): pre-existing sidecar on disk carrying future
        last_tool_at (2099, +10 min, +60s) with older last_wake_at is ignored at evaluation after
        restart; owner, project-agent and lanes views all report not-awake / copilot-no-response."""
        import wake_status

        admin, pid, (w_aid, w_actor, w_tok), _, _, _ = self._setup_project_and_agents()
        po_uid = self.create_account(admin, 'po-r20-ev', 'PoR20Ev!12345')
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/members/{po_uid}',
                                           {'role': 'owner'}, token=admin).status)
        po_tok, _, _ = self.login('po-r20-ev', 'PoR20Ev!12345')

        tid = f'{pid}-r20-ev-act'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Actionable task for pre-existing sidecar',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }

        now_s = self.service._now()
        now_iso_s = datetime.fromtimestamp(now_s, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        old_wake = datetime.fromtimestamp(now_s - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        plus_10m = datetime.fromtimestamp(now_s + 10 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        plus_60s = datetime.fromtimestamp(now_s + 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        past_tool = datetime.fromtimestamp(now_s - 5 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        far_future = '2099-01-01T00:00:00Z'

        # Seed a real sidecar first so directory/permissions exist
        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
            status='awake', reason=None, last_wake_at=old_wake, last_tool_at=None,
        ), token=w_tok).status)
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        wstore = self.service.__dict__['_wake_status_store']

        agent_snap = {
            'id': w_aid, 'enabled': True, 'last_seen_at': now_iso_s,
            'credentials': [{'id': 'c1', 'working': True, 'revoked': False}],
        }

        for label, future_ts in (('2099', far_future), ('plus-10m', plus_10m), ('plus-60s', plus_60s)):
            with self.subTest(case=label):
                # Plant pre-existing future last_tool_at directly on disk (bypassing write())
                rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
                rec['last_wake_at'] = old_wake
                rec['last_tool_at'] = future_ts
                rec['updated_at'] = now_iso_s
                sidecar_path.write_text(json.dumps(rec) + '\n', encoding='utf-8')
                wstore._cache.clear()
                self.service.__dict__.pop('_agent_last_write_at', None)

                # Direct evaluate() ignores future last_tool_at
                ev = wake_status.evaluate(agent_snap, rec, now=now_s, has_actionable_work=True, last_write_at=None)
                self.assertEqual(('not-awake', 'copilot-no-response'), (ev['wake_state'], ev['wake_reason']))

                # Server-recorded last_write_at still takes precedence over ignored future last_tool_at
                ev_srv = wake_status.evaluate(agent_snap, rec, now=now_s, has_actionable_work=True, last_write_at=past_tool)
                self.assertEqual('awake', ev_srv['wake_state'])

                # HTTP views after restart all report not-awake / copilot-no-response
                od = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
                self.assertEqual(('not-awake', 'copilot-no-response'),
                                 (od.data['wake']['wake_state'], od.data['wake']['wake_reason']))
                pl = self.request('GET', f'/v1/projects/{pid}/agents', token=po_tok)
                pl_item = next(a for a in pl.data['items'] if a['id'] == w_aid)
                self.assertEqual(('not-awake', 'copilot-no-response'),
                                 (pl_item['wake_state'], pl_item['wake_reason']))
                rl = self.request('GET', f'/v1/projects/{pid}/lanes', token=po_tok)
                lane = next(row for row in rl.data['items'] if row['actor'] == w_actor)
                self.assertIs(True, lane.get('agent_not_awake'))
                self.assertEqual('copilot-no-response', lane.get('wake_reason'))

        # Direct evaluate() with valid past last_tool_at keeps awake across restart
        rec_past = json.loads(sidecar_path.read_text(encoding='utf-8'))
        rec_past['last_tool_at'] = past_tool
        ev_past = wake_status.evaluate(agent_snap, rec_past, now=now_s, has_actionable_work=True, last_write_at=None)
        self.assertEqual('awake', ev_past['wake_state'])


class WakePathR21SublabelIdentityTests(ServerHarness):
    """kittrial-5bb.637 r21 R20-01 pins: credential sub-labels ('<agent_id>/w1') resolve their
    recognized namespace head for agent lookup, sidecar read, last_seen_at and last_write_at while
    retaining the FULL actor in the lane row and agent-not-awake trigger across endpoint fold,
    HTTP /lanes, and in-process coordinator wait."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents
    _wake_payload = WakePathProjectionTests._wake_payload

    def test_r21_r20_01_sublabel_stale_and_buffered_fold_unit(self):
        """Cross-platform pin on work._enrich_coordinator_lanes_wake: stale, buffered last_seen_at,
        and last_write_at for a '<agent_id>/w1' holder keep the full actor in row and trigger."""
        import tempfile
        import waiting
        import wake_status
        import work

        base = 1_800_000_000.0
        old_iso = datetime.fromtimestamp(base - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        fresh_iso = datetime.fromtimestamp(base - 10, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        sub_actor = 'ag-1/w1'

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wake_status.WakeStatusStore(root)
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': old_iso, 'last_wake_fp': 'deadbeef01234567', 'last_tool_at': None,
            }, now=base - 15 * 60)
            board = {'items': [{'lane': sub_actor, 'actor': sub_actor,
                                'held': [{'task': 'pp-1', 'whose_move': 'holder'}]}]}
            auth_stale = {
                'agents': {'ag-1': {'id': 'ag-1', 'enabled': True, 'last_seen_at': old_iso}},
                'credentials': {'c1': {
                    'id': 'c1', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': base + 3600, 'agent_raw_expires_at': base + 3600,
                }},
            }

            # 1. Stale sub-label holder -> heartbeat-missing with FULL actor in row & trigger
            out_stale = work._enrich_coordinator_lanes_wake(
                board, auth_stale, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': {}},
            )
            row_stale = out_stale['items'][0]
            self.assertEqual(sub_actor, row_stale.get('actor'))
            self.assertIs(True, row_stale.get('agent_not_awake'),
                          f'Sub-label holder must fire heartbeat-missing when stale: {row_stale}')
            self.assertEqual('heartbeat-missing', row_stale.get('wake_reason'))
            view_stale = waiting.coordinator_view([], out_stale)
            na_rows = view_stale['triggers']['agent-not-awake']
            self.assertEqual(1, len(na_rows), view_stale['triggers'])
            self.assertEqual(sub_actor, na_rows[0]['actor'])
            self.assertEqual('heartbeat-missing', na_rows[0]['reason'])

            # 2. Buffered last_seen_at keyed by agent ID clears heartbeat-missing -> copilot-no-response
            #    when no server write exists, then clears to awake when last_write_at is keyed by agent ID.
            out_buf_no_write = work._enrich_coordinator_lanes_wake(
                board, auth_stale, root,
                wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': {'ag-1': fresh_iso}},
            )
            self.assertEqual(sub_actor, out_buf_no_write['items'][0].get('actor'))
            self.assertIs(True, out_buf_no_write['items'][0].get('agent_not_awake'))
            self.assertEqual('copilot-no-response', out_buf_no_write['items'][0].get('wake_reason'))

            out_buf_with_write = work._enrich_coordinator_lanes_wake(
                board, auth_stale, root,
                wake_context={'now': base, 'raw_now': base,
                              'last_write_at': {'ag-1': fresh_iso}, 'last_seen_at': {'ag-1': fresh_iso}},
            )
            self.assertEqual(sub_actor, out_buf_with_write['items'][0].get('actor'))
            self.assertFalse(out_buf_with_write['items'][0].get('agent_not_awake'),
                             f'Buffered last_seen_at + last_write_at by agent ID must clear sub-label alert: {out_buf_with_write}')

    def test_r21_r20_01_sublabel_stale_and_buffered_in_process(self):
        """In-process pin (HTTP /lanes and InMemoryBackend coordinator_wait): stale and buffered
        cases for a '<agent_id>/w1' holder keep full actor in lane row and trigger."""
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator',
                                           {}, token=admin).status)
        sub_actor = f'{w_actor}/w1'
        tid = f'{pid}-r21-sub-inproc'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Held by sub-label in-process',
            'status': 'in_progress', 'assignee': sub_actor, 'review_state': 'none',
        }

        now_s = self.service._now()
        old_iso = datetime.fromtimestamp(now_s - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
            status='awake', reason=None, last_wake_at=None, last_tool_at=None,
        ), token=w_tok).status)

        # Age sidecar and persisted last_seen_at to 15 min ago and drop any buffered activity stamp
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        sc_rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        sc_rec['updated_at'] = old_iso
        sidecar_path.write_text(json.dumps(sc_rec) + '\n', encoding='utf-8')
        self.service.__dict__['_wake_status_store']._cache.clear()
        with self.service.store.lock:
            self.service._agent_activity.pop(w_aid, None)
            self.service.state['agents'][w_aid]['last_seen_at'] = old_iso
            disk_state = json.loads(self.service.store.path.read_text(encoding='utf-8'))
            disk_state['agents'][w_aid]['last_seen_at'] = old_iso
            self.service.store.path.write_text(json.dumps(disk_state), encoding='utf-8')
            self.service.store.unsaved_since = None

        # 1. Stale sub-label holder -> heartbeat-missing on BOTH /lanes and in-process coordinator wait
        rl_stale = self.request('GET', f'/v1/projects/{pid}/lanes', token=admin)
        self.assertEqual(200, rl_stale.status, rl_stale.data)
        lane_stale = next(row for row in rl_stale.data['items'] if row['actor'] == sub_actor)
        self.assertIs(True, lane_stale.get('agent_not_awake'),
                      f'HTTP /lanes must report heartbeat-missing for stale sub-label holder: {lane_stale}')
        self.assertEqual('heartbeat-missing', lane_stale.get('wake_reason'))

        cw_stale = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_stale.status, cw_stale.data)
        na_stale = [r for r in (cw_stale.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == sub_actor]
        self.assertEqual(1, len(na_stale),
                         f'In-process coordinator wait must emit heartbeat-missing with full sub-label actor: {cw_stale.data["triggers"]}')
        self.assertEqual('heartbeat-missing', na_stale[0].get('reason'))

        # 2. Buffered fresh activity stamp -> awake on BOTH /lanes and in-process coordinator wait
        self.assertEqual(200, self.request('GET', '/v1/agents/me', token=w_tok).status)
        with self.service.store.lock:
            self.assertIn(w_aid, self.service._agent_activity)
        rl_buf = self.request('GET', f'/v1/projects/{pid}/lanes', token=admin)
        self.assertEqual(200, rl_buf.status, rl_buf.data)
        lane_buf = next(row for row in rl_buf.data['items'] if row['actor'] == sub_actor)
        self.assertIsNot(True, lane_buf.get('agent_not_awake'),
                         f'Buffered heartbeat must clear /lanes alert for sub-label holder: {lane_buf}')

        cw_buf = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_buf.status, cw_buf.data)
        na_buf = [r for r in (cw_buf.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == sub_actor]
        self.assertEqual([], na_buf,
                         f'Buffered heartbeat must clear in-process wait alert for sub-label holder: {cw_buf.data["triggers"]}')

        # 3. Actionable copilot-no-response + last_write_at lookup by agent ID for sub-label holder
        sc_rec['updated_at'] = datetime.fromtimestamp(now_s, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        sc_rec['last_wake_at'] = old_iso
        sc_rec['last_tool_at'] = None
        sidecar_path.write_text(json.dumps(sc_rec) + '\n', encoding='utf-8')
        self.service.__dict__['_wake_status_store']._cache.clear()
        self.service.__dict__.pop('_agent_last_write_at', None)

        cw_nr = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_nr.status, cw_nr.data)
        na_nr = [r for r in (cw_nr.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == sub_actor]
        self.assertEqual(1, len(na_nr), cw_nr.data['triggers'])
        self.assertEqual('copilot-no-response', na_nr[0].get('reason'))

        self.service.__dict__.setdefault('_agent_last_write_at', {})[w_aid] = datetime.fromtimestamp(
            now_s - 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        rl_wr = self.request('GET', f'/v1/projects/{pid}/lanes', token=admin)
        lane_wr = next(row for row in rl_wr.data['items'] if row['actor'] == sub_actor)
        self.assertIsNot(True, lane_wr.get('agent_not_awake'))
        cw_wr = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        na_wr = [r for r in (cw_wr.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == sub_actor]
        self.assertEqual([], na_wr)

    @unittest.skipIf(_r20_endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_r21_r20_01_sublabel_stale_and_buffered_endpoint_backend(self):
        """Real EndpointBackend + endpoint.py subprocess pin: stale and buffered cases for a
        '<agent_id>/w1' holder keep the full actor in /lanes and agent-not-awake trigger."""
        import os
        import stat as stat_mod
        import sys
        import http_service
        import test_http_review_fixes as _r21_fixes

        kit_dir = Path(__file__).resolve().parents[1]
        root_holder = {}

        class _EndpointHarness(_r21_fixes.Harness):
            def make_backend(h):
                root = h.tmp / 'canonical'
                (root / 'projects' / 'pp' / '.beads').mkdir(parents=True, exist_ok=True)
                (root / 'projects' / 'pp' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
                (root / 'deployment.private.json').write_text(
                    json.dumps({'password': 'x', 'operators': []}), encoding='utf-8')
                (root / 'bin').mkdir(parents=True, exist_ok=True)
                tasks_file = root / 'stub_tasks.json'
                tasks_file.write_text('[]\n', encoding='utf-8')
                bd_script = root / 'bin' / 'bd'
                bd_script.write_text(
                    f'#!{sys.executable}\n'
                    'import json, sys\n'
                    'from pathlib import Path\n'
                    f'rows = json.loads(Path({str(tasks_file)!r}).read_text(encoding="utf-8"))\n'
                    'argv = sys.argv[1:]\n'
                    'if "export" in argv:\n'
                    '    for r in rows:\n'
                    '        print(json.dumps(r))\n'
                    'elif "list" in argv:\n'
                    '    print(json.dumps(rows))\n'
                    'else:\n'
                    '    print("{}")\n',
                    encoding='utf-8',
                )
                os.chmod(str(bd_script), stat_mod.S_IRWXU)
                root_holder['tasks_file'] = tasks_file
                return http_service.EndpointBackend(
                    sys.executable, str(kit_dir / 'endpoint.py'), str(root), service=h.service,
                )

        h = _EndpointHarness(methodName='runTest')
        h.setUp()
        self.addCleanup(h.tearDown)

        admin = h.admin_token()
        self.assertEqual(201, h.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'R21Sub'}, token=admin).status)
        rw = h.request('POST', '/v1/agents', {
            'name': 'r21-sub-worker', 'role': 'worker', 'projects': ['pp'],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=admin)
        self.assertEqual(201, rw.status, rw.data)
        w_aid = rw.data['agent']['id']
        w_actor = rw.data['agent']['actor']
        w_tok = rw.data['credential']['secret']
        sub_actor = f'{w_actor}/w1'

        rc = h.request('POST', '/v1/agents', {
            'name': 'r21-sub-coord', 'role': 'worker', 'projects': ['pp'],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=admin)
        self.assertEqual(201, rc.status, rc.data)
        c_aid = rc.data['agent']['id']
        c_tok = rc.data['credential']['secret']
        self.assertEqual(200, h.request('PUT', f'/v1/projects/pp/agents/{c_aid}/coordinator', {}, token=admin).status)

        now_s = h.service._now()
        old_iso = datetime.fromtimestamp(now_s - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        root_holder['tasks_file'].write_text(json.dumps([{
            'id': 'pp-r21-sub', 'title': 'Held by sub-label', 'issue_type': 'task',
            'status': 'in_progress', 'assignee': sub_actor, 'labels': [], 'comments': [],
            'created_by': 'admin', 'created_at': old_iso, 'updated_at': old_iso,
        }]) + '\n', encoding='utf-8')

        self.assertEqual(200, h.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 12,
            'poll_seconds': 20, 'status': 'awake', 'reason': None,
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok).status)

        # Age sidecar + persisted last_seen_at to 15 min ago and remove any buffered stamp
        sidecar_path = h.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        sc_rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        sc_rec['updated_at'] = old_iso
        sidecar_path.write_text(json.dumps(sc_rec) + '\n', encoding='utf-8')
        h.service.__dict__['_wake_status_store']._cache.clear()
        with h.service.store.lock:
            h.service._agent_activity.pop(w_aid, None)
            h.service.state['agents'][w_aid]['last_seen_at'] = old_iso
            disk_state = json.loads(h.service.store.path.read_text(encoding='utf-8'))
            disk_state['agents'][w_aid]['last_seen_at'] = old_iso
            h.service.store.path.write_text(json.dumps(disk_state), encoding='utf-8')
            h.service.store.unsaved_since = None

        # 1. Stale sub-label holder -> heartbeat-missing on /lanes AND EndpointBackend coordinator wait
        rl_stale = h.request('GET', '/v1/projects/pp/lanes', token=admin)
        self.assertEqual(200, rl_stale.status, rl_stale.data)
        lane_stale = next(row for row in rl_stale.data['items'] if row['actor'] == sub_actor)
        self.assertIs(True, lane_stale.get('agent_not_awake'),
                      f'Endpoint /lanes must report heartbeat-missing for stale sub-label: {lane_stale}')
        self.assertEqual('heartbeat-missing', lane_stale.get('wake_reason'))

        cw_stale = h.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_stale.status, cw_stale.data)
        na_stale = [r for r in (cw_stale.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == sub_actor]
        self.assertEqual(1, len(na_stale),
                         f'EndpointBackend wait must report heartbeat-missing with full sub-label actor: {cw_stale.data["triggers"]}')
        self.assertEqual('heartbeat-missing', na_stale[0].get('reason'))

        # 2. Buffered fresh activity stamp (persisted disk stays old_iso) -> awake on /lanes & wait
        self.assertEqual(200, h.request('GET', '/v1/agents/me', token=w_tok).status)
        with h.service.store.lock:
            self.assertIn(w_aid, h.service._agent_activity)
            self.assertIsNone(h.service.store.unsaved_since)
        persisted_after = json.loads(h.service.store.path.read_text(encoding='utf-8'))
        self.assertEqual(old_iso, persisted_after['agents'][w_aid]['last_seen_at'])

        rl_buf = h.request('GET', '/v1/projects/pp/lanes', token=admin)
        self.assertEqual(200, rl_buf.status, rl_buf.data)
        lane_buf = next(row for row in rl_buf.data['items'] if row['actor'] == sub_actor)
        self.assertIsNot(True, lane_buf.get('agent_not_awake'))

        cw_buf = h.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_buf.status, cw_buf.data)
        na_buf = [r for r in (cw_buf.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == sub_actor]
        self.assertEqual([], na_buf,
                         f'EndpointBackend wait must honour buffered heartbeat for sub-label holder: {cw_buf.data["triggers"]}')


class WakePathR21ProjectScopeTests(ServerHarness):
    """kittrial-5bb.637 r21 R20-02 pins: EndpointBackend handoff carries only agents in the
    requested project, and the fold checks current project eligibility (lanes holder_retired /
    project membership) so a retained assignment after grant removal is never changed by a
    foreign observation."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents
    _wake_payload = WakePathProjectionTests._wake_payload

    def test_r21_r20_02_foreign_buffered_agent_absent_from_handoff(self):
        """Two-project transport pin: a buffered foreign agent (and its last_write_at) MUST be
        absent from EndpointBackend.coordinator_wait's wake_context handoff."""
        from unittest import mock
        import http_service

        base = 1_800_000_000.0
        old_iso = datetime.fromtimestamp(base - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        fresh_iso = datetime.fromtimestamp(base - 10, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        class _FakeStore:
            lock = threading.Lock()
            path = Path('/tmp/unused-state.json')
            lock_path = Path('/tmp/unused-state.lock')

        class _FakeService:
            store = _FakeStore()
            credential_ttl = 30 * 86400

            def __init__(self):
                self.state = {
                    'users': {'u1': {'id': 'u1', 'disabled': False}},
                    'memberships': {'pp': {'u1': 'owner'}, 'qq': {'u1': 'owner'}},
                    'agents': {
                        'ag-local': {'id': 'ag-local', 'owner': 'u1', 'enabled': True, 'projects': ['pp'], 'last_seen_at': old_iso},
                        'ag-foreign-buf': {'id': 'ag-foreign-buf', 'owner': 'u1', 'enabled': True, 'projects': ['qq'], 'last_seen_at': old_iso},
                        'ag-foreign-quiet': {'id': 'ag-foreign-quiet', 'owner': 'u1', 'enabled': True, 'projects': ['qq'], 'last_seen_at': old_iso},
                    },
                }
                self._agent_last_write_at = {'ag-local': fresh_iso, 'ag-foreign-buf': fresh_iso}
                self._agent_activity = {'ag-local': object(), 'ag-foreign-buf': object()}

            def _expiry_now(self):
                return base

            def _raw_now(self):
                return base

            def _now(self):
                return base

            def _agent_last_seen(self, rec):
                return fresh_iso if rec.get('id') in self._agent_activity else rec.get('last_seen_at')

            def bind_actor(self, principal, _arg):
                return principal.actor

        svc = _FakeService()
        backend = object.__new__(http_service.EndpointBackend)
        backend.service = svc
        captured = {}

        def _fake_endpoint(action, project, actor, args, **kwargs):
            captured['extra'] = kwargs.get('extra')
            return {'returncode': 0, 'stdout': json.dumps({'form': 'coordinator', 'triggers': {}, 'items': []}), 'stderr': ''}

        principal = type('P', (), {
            'user_id': 'u1', 'via': 'credential', 'credential_id': 'c1',
            'session_hash': None, 'actor': 'coord-1',
        })()
        with mock.patch.object(backend, '_endpoint', side_effect=_fake_endpoint):
            backend.coordinator_wait('pp', principal, 15)

        wk = (captured.get('extra') or {}).get('wake_context') or {}
        seen_map = wk.get('last_seen_at') or {}
        writes_map = wk.get('last_write_at') or {}
        self.assertEqual(fresh_iso, seen_map.get('ag-local'))
        self.assertNotIn('ag-foreign-buf', seen_map,
                         f'Buffered foreign agent must be absent from handoff last_seen_at: {seen_map}')
        self.assertNotIn('ag-foreign-quiet', seen_map)
        self.assertEqual(fresh_iso, writes_map.get('ag-local'))
        self.assertNotIn('ag-foreign-buf', writes_map,
                         f'Foreign agent must be absent from handoff last_write_at: {writes_map}')

    def test_r21_r20_02_retained_assignment_after_grant_removal_fold_and_in_process(self):
        """Cross-platform pin: after grant removal, a retained assignment flagged holder_retired
        is not enriched by foreign durable state, sidecar, or buffered observations (both
        work._enrich_coordinator_lanes_wake unit fold and in-process HTTP /lanes + wait)."""
        import tempfile
        import wake_status
        import work

        # 1. Unit fold pin (work._enrich_coordinator_lanes_wake)
        base = 1_800_000_000.0
        sidecar_old = datetime.fromtimestamp(base - 1800, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        persisted_old = datetime.fromtimestamp(base - 1500, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        foreign_obs_800 = datetime.fromtimestamp(base - 800, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        foreign_fresh = datetime.fromtimestamp(base - 10, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wake_status.WakeStatusStore(root)
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }, now=base - 1800)
            retired_board = {'items': [{
                'lane': 'ag-1', 'actor': 'ag-1', 'holder_retired': True,
                'held': [{'task': 'pp-1', 'whose_move': 'holder', 'flags': ['holder_retired']}],
            }]}
            auth_foreign = {
                'users': {'u1': {'id': 'u1', 'superuser': True, 'disabled': False}},
                'memberships': {'pp': {'u1': 'owner'}, 'qq': {'u1': 'owner'}},
                'agents': {'ag-1': {'id': 'ag-1', 'owner': 'u1', 'enabled': True,
                                    'projects': ['qq'], 'last_seen_at': persisted_old}},
                'credentials': {'c1': {
                    'id': 'c1', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': base + 3600, 'agent_raw_expires_at': base + 3600,
                }},
            }
            for label, obs in (('none', {}), ('aged-800s', {'ag-1': foreign_obs_800}), ('fresh', {'ag-1': foreign_fresh})):
                with self.subTest(fold_obs=label):
                    out = work._enrich_coordinator_lanes_wake(
                        retired_board, auth_foreign, root,
                        wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': obs},
                    )
                    self.assertIsNone(out['items'][0].get('agent_not_awake'),
                                      f'Retired/removed holder must not be enriched by fold ({label}): {out}')

        # 2. In-process HTTP pin: grant removed on pid while active in foreign project qq
        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(201, self.request('POST', '/v1/projects', {'project_id': 'qq', 'name': 'ForeignQ'}, token=admin).status)
        self.assertEqual(200, self.request('PATCH', f'/v1/agents/{w_aid}', {'projects': [pid, 'qq']}, token=admin).status)
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator', {}, token=admin).status)

        tid = f'{pid}-r21-retired'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Retained assignment after grant removal',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }
        now_s = self.service._now()
        sc_1800 = datetime.fromtimestamp(now_s - 1800, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        seen_1500 = datetime.fromtimestamp(now_s - 1500, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        self.assertEqual(200, self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
            status='awake', reason=None, last_wake_at=None, last_tool_at=None,
        ), token=w_tok).status)
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        sc_rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        sc_rec['updated_at'] = sc_1800
        sidecar_path.write_text(json.dumps(sc_rec) + '\n', encoding='utf-8')
        self.service.__dict__['_wake_status_store']._cache.clear()
        with self.service.store.lock:
            self.service._agent_activity.pop(w_aid, None)
            self.service.state['agents'][w_aid]['last_seen_at'] = seen_1500

        # Remove project grant on pid (assignment remains open, lanes flags holder_retired)
        self.assertEqual(200, self.request('DELETE', f'/v1/projects/{pid}/agents/{w_aid}', token=admin).status)

        cw_before = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_before.status, cw_before.data)
        na_before = [r for r in (cw_before.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual([], na_before,
                         f'Retained assignment after grant removal must not emit agent-not-awake: {cw_before.data["triggers"]}')
        fp_before = cw_before.data['fingerprint']

        rl_before = self.request('GET', f'/v1/projects/{pid}/lanes', token=admin)
        lane_before = next(row for row in rl_before.data['items'] if row['actor'] == w_actor)
        self.assertTrue(lane_before.get('holder_retired'))
        self.assertIsNone(lane_before.get('agent_not_awake'))

        # Foreign fresh observation (auth on qq / agents/me) must leave pid wait & fingerprint identical
        self.assertEqual(200, self.request('GET', '/v1/agents/me', token=w_tok).status)
        cw_after = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_after.status, cw_after.data)
        self.assertEqual([], [r for r in (cw_after.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor])
        self.assertEqual(fp_before, cw_after.data['fingerprint'])

    @unittest.skipIf(_r20_endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_r21_r20_02_retained_assignment_after_grant_removal_endpoint_backend(self):
        """Real EndpointBackend + endpoint.py subprocess pin reproducing codexrev R20-02:
        sidecar aged 1800s, persisted heartbeat 1500s, grant removed on pp -> neither an 800s
        nor a fresh foreign buffered observation changes heartbeat-missing or wait fingerprint."""
        import os
        import stat as stat_mod
        import sys
        import http_service
        import test_http_review_fixes as _r21_fixes

        kit_dir = Path(__file__).resolve().parents[1]
        root_holder = {}

        class _EndpointHarness(_r21_fixes.Harness):
            def make_backend(h):
                root = h.tmp / 'canonical'
                for p in ('pp', 'qq'):
                    (root / 'projects' / p / '.beads').mkdir(parents=True, exist_ok=True)
                    (root / 'projects' / p / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
                (root / 'deployment.private.json').write_text(
                    json.dumps({'password': 'x', 'operators': []}), encoding='utf-8')
                (root / 'bin').mkdir(parents=True, exist_ok=True)
                tasks_file = root / 'stub_tasks.json'
                tasks_file.write_text('[]\n', encoding='utf-8')
                bd_script = root / 'bin' / 'bd'
                bd_script.write_text(
                    f'#!{sys.executable}\n'
                    'import json, sys\n'
                    'from pathlib import Path\n'
                    f'rows = json.loads(Path({str(tasks_file)!r}).read_text(encoding="utf-8"))\n'
                    'argv = sys.argv[1:]\n'
                    'if "export" in argv:\n'
                    '    for r in rows:\n'
                    '        print(json.dumps(r))\n'
                    'elif "list" in argv:\n'
                    '    print(json.dumps(rows))\n'
                    'else:\n'
                    '    print("{}")\n',
                    encoding='utf-8',
                )
                os.chmod(str(bd_script), stat_mod.S_IRWXU)
                root_holder['tasks_file'] = tasks_file
                return http_service.EndpointBackend(
                    sys.executable, str(kit_dir / 'endpoint.py'), str(root), service=h.service,
                )

        h = _EndpointHarness(methodName='runTest')
        h.setUp()
        self.addCleanup(h.tearDown)

        admin = h.admin_token()
        self.assertEqual(201, h.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'R21P'}, token=admin).status)
        self.assertEqual(201, h.request('POST', '/v1/projects', {'project_id': 'qq', 'name': 'R21Q'}, token=admin).status)

        rw = h.request('POST', '/v1/agents', {
            'name': 'r21-scope-worker', 'role': 'worker', 'projects': ['pp', 'qq'],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=admin)
        self.assertEqual(201, rw.status, rw.data)
        w_aid = rw.data['agent']['id']
        w_actor = rw.data['agent']['actor']
        w_tok = rw.data['credential']['secret']

        rc = h.request('POST', '/v1/agents', {
            'name': 'r21-scope-coord', 'role': 'worker', 'projects': ['pp'],
            'scopes': ['read', 'tasks', 'records', 'checkpoints', 'reviews'],
        }, token=admin)
        self.assertEqual(201, rc.status, rc.data)
        c_aid = rc.data['agent']['id']
        c_tok = rc.data['credential']['secret']
        self.assertEqual(200, h.request('PUT', f'/v1/projects/pp/agents/{c_aid}/coordinator', {}, token=admin).status)

        now_s = h.service._now()
        sc_1800 = datetime.fromtimestamp(now_s - 1800, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        seen_1500 = datetime.fromtimestamp(now_s - 1500, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        root_holder['tasks_file'].write_text(json.dumps([{
            'id': 'pp-r21-ret', 'title': 'Retained after grant removal', 'issue_type': 'task',
            'status': 'in_progress', 'assignee': w_actor, 'labels': [], 'comments': [],
            'created_by': 'admin', 'created_at': sc_1800, 'updated_at': sc_1800,
        }]) + '\n', encoding='utf-8')

        self.assertEqual(200, h.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 12,
            'poll_seconds': 20, 'status': 'awake', 'reason': None,
            'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
        }, token=w_tok).status)

        sidecar_path = h.service.store.path.parent / 'wake-status' / f'{w_aid}.json'
        sc_rec = json.loads(sidecar_path.read_text(encoding='utf-8'))
        sc_rec['updated_at'] = sc_1800
        sidecar_path.write_text(json.dumps(sc_rec) + '\n', encoding='utf-8')
        h.service.__dict__['_wake_status_store']._cache.clear()
        with h.service.store.lock:
            h.service._agent_activity.pop(w_aid, None)
            h.service.state['agents'][w_aid]['last_seen_at'] = seen_1500
            disk_state = json.loads(h.service.store.path.read_text(encoding='utf-8'))
            disk_state['agents'][w_aid]['last_seen_at'] = seen_1500
            h.service.store.path.write_text(json.dumps(disk_state), encoding='utf-8')
            h.service.store.unsaved_since = None

        # Remove project grant on pp (worker remains granted on qq; assignment in pp stays open)
        self.assertEqual(200, h.request('DELETE', f'/v1/projects/pp/agents/{w_aid}', token=admin).status)

        cw_base = h.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_base.status, cw_base.data)
        na_base = [r for r in (cw_base.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
        self.assertEqual([], na_base,
                         f'EndpointBackend wait must not enrich retired holder after grant removal: {cw_base.data["triggers"]}')
        fp_base = cw_base.data['fingerprint']

        # Buffered foreign observation aged 800s in qq (via service clock) -> no trigger, same fingerprint
        orig_now = h.service._now
        try:
            h.service._now = lambda: now_s - 800
            self.assertEqual(200, h.request('GET', '/v1/agents/me', token=w_tok).status)
        finally:
            h.service._now = orig_now
        cw_800 = h.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_800.status, cw_800.data)
        self.assertEqual([], [r for r in (cw_800.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor])
        self.assertEqual(fp_base, cw_800.data['fingerprint'])

        # Fresh foreign observation in qq -> still no trigger, same fingerprint
        self.assertEqual(200, h.request('GET', '/v1/agents/me', token=w_tok).status)
        cw_fresh = h.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
        self.assertEqual(200, cw_fresh.status, cw_fresh.data)
        self.assertEqual([], [r for r in (cw_fresh.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor])
        self.assertEqual(fp_base, cw_fresh.data['fingerprint'])


class WakePathR21FractionalFutureToolTimeTests(ServerHarness):
    """kittrial-5bb.637 r21 R20-03 pins: fractional future last_tool_at (T+0.750s against server
    T+0.250s) is rejected to None before serialization/digest at write and ignored at evaluate,
    while the equality case (T+0.250s == server T+0.250s) stays awake."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents
    _wake_payload = WakePathProjectionTests._wake_payload

    def test_r21_r20_03_fractional_future_rejected_at_write_and_evaluate_and_equality_stays_awake(self):
        """T+0.750s against server T+0.250s -> POST 200, stored None, copilot-no-response on
        write + HTTP views + direct evaluate; T+0.250s == server T+0.250s -> stays awake."""
        import wake_status

        admin, pid, (w_aid, w_actor, w_tok), _, (c_aid, _, c_tok), _ = self._setup_project_and_agents()
        self.assertEqual(200, self.request('PUT', f'/v1/projects/{pid}/agents/{c_aid}/coordinator',
                                           {}, token=admin).status)
        tid = f'{pid}-r21-frac'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': 'Actionable task for R20-03',
            'status': 'in_progress', 'assignee': w_actor, 'review_state': 'none',
        }

        t_sec = int(self.service._now()) + 1
        server_now = float(t_sec) + 0.250
        t_whole_iso = datetime.fromtimestamp(t_sec, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        t_250_iso = datetime.fromtimestamp(t_sec, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.250Z')
        t_750_iso = datetime.fromtimestamp(t_sec, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.750Z')
        old_wake = datetime.fromtimestamp(t_sec - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        sidecar_path = self.service.store.path.parent / 'wake-status' / f'{w_aid}.json'

        orig_now = self.service._now
        self.service._now = lambda: server_now
        try:
            # 1. Fractional future (T+0.750s vs server T+0.250s) at write -> POST 200, last_tool_at=None,
            #    and owner detail / lanes / coordinator wait report not-awake / copilot-no-response
            rp_fut = self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
                status='awake', reason=None, last_wake_at=old_wake, last_tool_at=t_750_iso,
            ), token=w_tok)
            self.assertEqual(200, rp_fut.status, rp_fut.data)
            self.assertIsNone(
                (rp_fut.data.get('wake_status') or {}).get('last_tool_at'),
                f'Fractional future T+0.750s vs server T+0.250s must be ignored to None: {rp_fut.data}',
            )
            disk_fut = json.loads(sidecar_path.read_text(encoding='utf-8'))
            self.assertIsNone(disk_fut.get('last_tool_at'))
            self.service.__dict__.pop('_agent_last_write_at', None)

            od_fut = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
            self.assertEqual(200, od_fut.status, od_fut.data)
            self.assertEqual(('not-awake', 'copilot-no-response'),
                             (od_fut.data['wake']['wake_state'], od_fut.data['wake']['wake_reason']))

            rl_fut = self.request('GET', f'/v1/projects/{pid}/lanes', token=admin)
            lane_fut = next(row for row in rl_fut.data['items'] if row['actor'] == w_actor)
            self.assertIs(True, lane_fut.get('agent_not_awake'))
            self.assertEqual('copilot-no-response', lane_fut.get('wake_reason'))

            cw_fut = self.request('GET', '/v1/agents/me/wait?form=coordinator', token=c_tok)
            na_fut = [r for r in (cw_fut.data['triggers'].get('agent-not-awake') or []) if r.get('actor') == w_actor]
            self.assertEqual(1, len(na_fut), cw_fut.data['triggers'])
            self.assertEqual('copilot-no-response', na_fut[0].get('reason'))

            # 2. Direct evaluate() with raw fractional T+0.750s vs server T+0.250s -> copilot-no-response
            agent_snap = {
                'id': w_aid, 'enabled': True, 'last_seen_at': t_whole_iso,
                'credentials': [{'id': 'c1', 'working': True, 'revoked': False}],
            }
            raw_sc_fut = dict(disk_fut, last_tool_at=t_750_iso)
            ev_fut = wake_status.evaluate(agent_snap, raw_sc_fut, now=server_now,
                                          has_actionable_work=True, last_write_at=None)
            self.assertEqual(('not-awake', 'copilot-no-response'), (ev_fut['wake_state'], ev_fut['wake_reason']))

            # 3. Equality case (T+0.250s == server T+0.250s) stays valid and awake at write and evaluate
            rp_eq = self.request('POST', '/v1/agents/me/wake-status', self._wake_payload(
                status='awake', reason=None, last_wake_at=old_wake, last_tool_at=t_250_iso,
            ), token=w_tok)
            self.assertEqual(200, rp_eq.status, rp_eq.data)
            self.assertEqual(t_whole_iso, (rp_eq.data.get('wake_status') or {}).get('last_tool_at'))
            self.service.__dict__.pop('_agent_last_write_at', None)

            od_eq = self.request('GET', f'/v1/agents/{w_aid}', token=admin)
            self.assertEqual(200, od_eq.status, od_eq.data)
            self.assertEqual('awake', od_eq.data['wake']['wake_state'])

            raw_sc_eq = dict(disk_fut, last_tool_at=t_250_iso)
            ev_eq = wake_status.evaluate(agent_snap, raw_sc_eq, now=server_now,
                                         has_actionable_work=True, last_write_at=None)
            self.assertEqual('awake', ev_eq['wake_state'])
        finally:
            self.service._now = orig_now


class WakePathR22MergePinsTests(ServerHarness):
    """RULING-kitco-k637r22-blocked1 merge pins: Q1 (held-wait sibling non-wake) and Q4 (reassigned-away under partial recovery)."""

    _setup_project_and_agents = WakePathProjectionTests._setup_project_and_agents

    def test_q1_held_wait_sibling_named_review_does_not_wake(self):
        """RULING Q1 pin: held-wait twin of test_m11 — a same-owner sibling delivery with a named request does NOT wake."""
        admin, pid, (w_aid, w_actor, w_tok), (r_aid, r_actor, r_tok), _, _other_uid = self._setup_project_and_agents()
        # Baseline plain wait fingerprint before any task exists
        base_w = self.request('GET', '/v1/agents/me/wait', token=w_tok)
        self.assertEqual(200, base_w.status, base_w.data)
        since = base_w.data['fingerprint']
        self.assertEqual([], base_w.data['items'])

        # Sibling agent r_actor (same owner: admin) claims & delivers; request-review names w_actor
        created = self.request('POST', f'/v1/projects/{pid}/tasks', {'title': 'Sibling held-wait delivery'},
                               token=admin, key='r22-q1-create')
        self.assertEqual(201, created.status, created.data)
        tid = (created.data.get('task') or created.data)['id']
        self.assertEqual(200, self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/claim', {}, token=r_tok).status)
        contrib = self.request('POST', f'/v1/projects/{pid}/tasks/{tid}/reviews', {
            'operation': 'contribute', 'base_commit': '0' * 40, 'commit': '1' * 40,
            'bundle_sha256': 'a' * 64, 'summary': 'sibling impl', 'supersedes': None,
        }, token=r_tok, key='r22-q1-contrib')
        self.assertIn(contrib.status, (200, 201), contrib.data)
        records = self.backend.state['contributions'][tid]
        cid = records[-1]['id']
        with self.service.store.lock:
            records.append({
                'id': 'req-review-r22-q1', 'task_id': tid, 'kind': 'request-review',
                'contribution_id': cid, 'reviewer': w_actor, 'actor': admin,
                'created_at': '2026-12-12T00:00:00Z',
            })
        self.backend.state['tasks'][tid]['pending_review_requests'] = [
            {'request': 'req-review-r22-q1', 'reviewer': w_actor, 'contribution': cid}
        ]
        # Verify the real owner read DOES return tid in 'named' (so Q1's gate is what suppresses it!)
        self.assertIn(tid, [row['id'] for row in self.backend.agent_owner_rows(pid, w_actor)['named']])

        held = self.request('GET', f'/v1/agents/me/wait?timeout=1&since={since}', token=w_tok)
        self.assertEqual(200, held.status, held.data)
        self.assertIs(False, held.data['changed'], held.data)
        self.assertEqual([], held.data['items'], held.data)
        self.assertTrue(held.data.get('wait', {}).get('timed_out'), held.data)

    def test_q4_incomplete_held_read_preserves_visible_reassigned_away_row(self):
        """RULING Q4 pin: an incomplete held read whose page shows a reassigned-away row still returns that row with partial=True."""
        import http_service
        from unittest import mock
        _admin, pid, (_w_aid, w_actor, w_tok), _, (_o_aid, o_actor, _), _ = self._setup_project_and_agents()
        base_w = self.request('GET', '/v1/agents/me/wait', token=w_tok)
        self.assertEqual(200, base_w.status, base_w.data)
        since = base_w.data['fingerprint']
        self.assertEqual([], base_w.data['items'])

        tid = f'{pid}-r22-q4-reassigned'
        reassigned_row = {
            'id': tid, 'project_id': pid, 'title': 'Moved away during partial read',
            'status': 'in_progress', 'assignee': o_actor, 'review_state': 'none',
            'assignment_notices': [{
                'operation_id': 'assign-op-r22-q4',
                'project': pid, 'task': tid, 'assigned_by': 'coord-1',
                'from': w_actor, 'to': o_actor, 'at': '2026-12-12T10:00:00Z',
                'reason': 'Rebalanced',
            }],
        }
        orig_tasks = http_service.ApiHandler._agent_project_tasks
        with mock.patch.object(
            http_service.ApiHandler, '_agent_project_tasks',
            lambda handler, project_id, many=False: {'tasks': [dict(reassigned_row)], 'complete': False, 'queue': {}},
        ), mock.patch.object(
            self.backend, 'agent_owner_rows',
            lambda project_id, actor: {'own': [], 'named': [], 'complete': True},
            create=True,
        ):
            # Confirm partial=True branch was entered (unchanged would raise 503; changed returns 200 with row)
            held = self.request('GET', f'/v1/agents/me/wait?timeout=1&since={since}', token=w_tok)
            self.assertEqual(200, held.status, held.data)
            self.assertIs(True, held.data['changed'], held.data)
            self.assertEqual([tid], [item['task'] for item in held.data['items']], held.data)
            self.assertEqual('reassigned-away', held.data['items'][0]['review_state'])
            # Re-polling with the new fingerprint on the SAME incomplete snapshot must raise 503 (proving partial=True!)
            unchanged = self.request('GET', f'/v1/agents/me/wait?timeout=1&since={held.data["fingerprint"]}', token=w_tok)
            self.assertEqual(503, unchanged.status, unchanged.data)
        self.assertIsNotNone(orig_tasks)


class WakePathR22ReviewFixesTests(unittest.TestCase):
    """Tests-first pins for codexrev r21 items R21-04 (unconditional handoff owner check) and R21-05 (fold grant check)."""

    def test_r22_r21_04_grant_listed_agent_without_owner_excluded_from_handoff(self):
        """R21-04: a grant-listed agent record with no owner is absent from both outgoing handoff maps."""
        import threading
        from unittest import mock
        import http_service

        base = 1_800_000_000.0
        old_iso = datetime.fromtimestamp(base - 15 * 60, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        fresh_iso = datetime.fromtimestamp(base - 10, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        class _FakeStore:
            lock = threading.Lock()
            path = Path('/tmp/unused-state.json')
            lock_path = Path('/tmp/unused-state.lock')

        def _run_handoff(state_dict):
            class _FakeService:
                store = _FakeStore()
                credential_ttl = 30 * 86400

                def __init__(self):
                    self.state = state_dict
                    self._agent_last_write_at = {'ag-owned': fresh_iso, 'ag-no-owner': fresh_iso}
                    self._agent_activity = {'ag-owned': object(), 'ag-no-owner': object()}

                def _expiry_now(self):
                    return base

                def _raw_now(self):
                    return base

                def _now(self):
                    return base

                def _agent_last_seen(self, rec):
                    return fresh_iso if rec.get('id') in self._agent_activity else rec.get('last_seen_at')

                def bind_actor(self, principal, _arg):
                    return principal.actor

            svc = _FakeService()
            backend = object.__new__(http_service.EndpointBackend)
            backend.service = svc
            captured = {}

            def _fake_endpoint(action, project, actor, args, **kwargs):
                captured['extra'] = kwargs.get('extra')
                return {'returncode': 0, 'stdout': json.dumps({'form': 'coordinator', 'triggers': {}, 'items': []}), 'stderr': ''}

            principal = type('P', (), {
                'user_id': 'u1', 'via': 'credential', 'credential_id': 'c1',
                'session_hash': None, 'actor': 'coord-1',
            })()
            with mock.patch.object(backend, '_endpoint', side_effect=_fake_endpoint):
                backend.coordinator_wait('pp', principal, 15)
            wk = (captured.get('extra') or {}).get('wake_context') or {}
            return wk.get('last_seen_at') or {}, wk.get('last_write_at') or {}

        # Case 1: users + memberships present; ag-no-owner lacks 'owner' while ag-owned has eligible owner u1
        seen_map, writes_map = _run_handoff({
            'users': {'u1': {'id': 'u1', 'disabled': False}},
            'memberships': {'pp': {'u1': 'owner'}},
            'agents': {
                'ag-owned': {'id': 'ag-owned', 'owner': 'u1', 'enabled': True, 'projects': ['pp'], 'last_seen_at': old_iso},
                'ag-no-owner': {'id': 'ag-no-owner', 'enabled': True, 'projects': ['pp'], 'last_seen_at': old_iso},
            },
        })
        self.assertEqual(fresh_iso, seen_map.get('ag-owned'))
        self.assertEqual(fresh_iso, writes_map.get('ag-owned'))
        self.assertNotIn('ag-no-owner', seen_map,
                         f'Grant-listed agent with no owner must be absent from last_seen_at: {seen_map}')
        self.assertNotIn('ag-no-owner', writes_map,
                         f'Grant-listed agent with no owner must be absent from last_write_at: {writes_map}')

        # Case 2: incomplete state with no 'users' map fails closed for both
        seen_incomplete, writes_incomplete = _run_handoff({
            'agents': {
                'ag-owned': {'id': 'ag-owned', 'owner': 'u1', 'enabled': True, 'projects': ['pp'], 'last_seen_at': old_iso},
                'ag-no-owner': {'id': 'ag-no-owner', 'enabled': True, 'projects': ['pp'], 'last_seen_at': old_iso},
            },
        })
        self.assertEqual({}, seen_incomplete)
        self.assertEqual({}, writes_incomplete)

    def test_r22_r21_05_fold_project_grant_check_independent_of_retirement_zero_sidecar_reads(self):
        """R21-05: explicit project, eligible owner, missing agent grant, with either stale retirement flag
        or disabled holder -> fold makes zero sidecar reads (kills deletion of work.py project-grant check)."""
        import tempfile
        from unittest import mock
        import wake_status
        import work

        base = 1_800_000_000.0
        persisted_old = datetime.fromtimestamp(base - 1500, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = wake_status.WakeStatusStore(root)
            store.write('ag-1', {
                'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
                'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6,
                'poll_seconds': 30, 'status': 'awake', 'reason': None,
                'last_wake_at': None, 'last_wake_fp': None, 'last_tool_at': None,
            }, now=base - 1800)

            real_read = wake_status.WakeStatusStore.read
            cases = (
                ('stale_retirement_flag', True, False, []),
                ('disabled_holder', False, True, ['holder_retired']),
            )
            for label, enabled, retired, flags in cases:
                with self.subTest(case=label):
                    reads = []

                    def _counting_read(self_store, agent_id, _orig=real_read):
                        reads.append(agent_id)
                        return _orig(self_store, agent_id)

                    board = {'items': [{
                        'lane': 'ag-1', 'actor': 'ag-1', 'holder_retired': retired,
                        'held': [{'task': 'pp-1', 'whose_move': 'holder', 'flags': list(flags)}],
                    }]}
                    auth_missing_grant = {
                        'users': {'u1': {'id': 'u1', 'disabled': False}},
                        'memberships': {'pp': {'u1': 'owner'}, 'qq': {'u1': 'owner'}},
                        'agents': {'ag-1': {'id': 'ag-1', 'owner': 'u1', 'enabled': enabled,
                                            'projects': ['qq'], 'last_seen_at': persisted_old}},
                        'credentials': {'c1': {
                            'id': 'c1', 'agent_id': 'ag-1', 'revoked': False,
                            'expires_at': base + 3600, 'agent_raw_expires_at': base + 3600,
                        }},
                    }
                    with mock.patch.object(wake_status.WakeStatusStore, 'read', _counting_read):
                        out = work._enrich_coordinator_lanes_wake(
                            board, auth_missing_grant, root,
                            wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': {}},
                            project_id='pp',
                        )
                    self.assertEqual(0, len(reads),
                                     f'Fold must make zero sidecar reads when project grant is missing ({label}): {reads}')
                    self.assertIsNone(out['items'][0].get('agent_not_awake'),
                                      f'Fold must not enrich missing-grant holder ({label}): {out}')

            # Positive control: still granted 'pp', disabled holder -> reads sidecar and reports agent-disabled
            ctrl_reads = []

            def _ctrl_read(self_store, agent_id, _orig=real_read):
                ctrl_reads.append(agent_id)
                return _orig(self_store, agent_id)

            ctrl_board = {'items': [{
                'lane': 'ag-1', 'actor': 'ag-1', 'holder_retired': True,
                'held': [{'task': 'pp-1', 'whose_move': 'holder', 'flags': ['holder_retired']}],
            }]}
            auth_still_granted = {
                'users': {'u1': {'id': 'u1', 'disabled': False}},
                'memberships': {'pp': {'u1': 'owner'}, 'qq': {'u1': 'owner'}},
                'agents': {'ag-1': {'id': 'ag-1', 'owner': 'u1', 'enabled': False,
                                    'projects': ['pp', 'qq'], 'last_seen_at': persisted_old}},
                'credentials': {'c1': {
                    'id': 'c1', 'agent_id': 'ag-1', 'revoked': False,
                    'expires_at': base + 3600, 'agent_raw_expires_at': base + 3600,
                }},
            }
            with mock.patch.object(wake_status.WakeStatusStore, 'read', _ctrl_read):
                ctrl_out = work._enrich_coordinator_lanes_wake(
                    ctrl_board, auth_still_granted, root,
                    wake_context={'now': base, 'raw_now': base, 'last_write_at': {}, 'last_seen_at': {}},
                    project_id='pp',
                )
            self.assertEqual(['ag-1'], ctrl_reads)
            self.assertIs(True, ctrl_out['items'][0].get('agent_not_awake'))
            self.assertEqual('agent-disabled', ctrl_out['items'][0].get('wake_reason'))


if __name__ == '__main__':
    unittest.main()
