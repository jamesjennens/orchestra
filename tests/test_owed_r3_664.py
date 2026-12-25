"""kittrial-5bb.664 (B) r3: fix round tests for Codex REQUEST CHANGES items F1-F8.

Covers every item in rc-664r2.json:
- F1 (664r2-f1-c3-all-outcomes): one locked _agent_may_read re-check before ANY per-project
  outcome (rows, unreadable tasks, non-403/403 HttpError, unexpected shape, truncation) is published.
- F2 (664r2-f2-f7-advisories-and-overdue): tolerant-replay advisories (unreadable_tasks / damaged)
  carried as {task, reason} while keeping the recovered task listed; scoped properly.
- F3 (664r2-f3-same-facts-both-halves): real HTTP checkpoint and contribution+approval writes
  (not planted comments) produce matching items and since values on InProcessBackend and EndpointBackend.
- F4 (664r2-f4-actor-through-merges): waiting_on_actor survives both delivery merges and Q1 applies
  across competing episodes on a task before returning it.
- F5 (664r2-f5-one-row-per-task): consolidate by (project, task) before sorting and paging:
  lane precedence (Q1), oldest applicable start, earliest due; cover HTTP-read overlap too.
- F6 (664r2-f6-stale-waits): stale waits (> STALE_DAYS) are included oldest-first on both transports;
  truncated and complete are honest when any page or age group is uncovered.
- F7 (664r2-f2-f7-advisories-and-overdue): overdue computed from the effective due_at (earlier of
  expect_by and move due), keeping unknown-start handling.
- F8 (664r2-f8-owed-by-actor): emit owed_by='waiting_on_actor' when waiting_on_actor names the caller
  (and 'wait' otherwise).

Tests first: every test in this module MUST fail on c43100d0. Fixtures only.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_authority
import http_service
import lane_state
import review_workflow as rw
import waits
import work
from http_auth import HttpError, Service, Store
from requirements import canonical_bytes
from test_http_service import ADMIN, ADMIN_PASSWORD, ServerHarness
from test_http_web import TeamHarness
from test_owed_r2_664 import _Completed, append_request_changes, append_wait, iso, make_open_task

try:
    import endpoint
except ImportError:  # fcntl: POSIX only (Windows skips endpoint classes)
    endpoint = None

POSIX = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')


def append_contribution(row, assignee, delivered_at, cid=None):
    cid = cid or ('contrib-' + row['id'])
    contrib = {
        'schema_version': 1, 'operation': 'contribute', 'operation_id': 'op-' + cid,
        'task': row['id'], 'previous': None, 'repository': 'ssh://git/example',
        'commit': 'a' * 40, 'base_commit': 'b' * 40,
        'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'c' * 64},
        'summary': 'Delivered', 'supersedes': None,
    }
    row.setdefault('comments', []).append({
        'id': cid, 'issue_id': row['id'], 'author': assignee, 'created_at': iso(delivered_at),
        'text': rw.PREFIX + canonical_bytes(contrib).decode(),
    })
    return cid


def append_approval(row, reviewer, cid, approved_at, app_id=None, next_actor_id=None, due_at=None):
    app_id = app_id or ('app-' + row['id'])
    payload = {
        'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-' + app_id,
        'task': row['id'], 'previous': cid, 'contribution': cid,
        'summary': 'Approved for integration.',
    }
    if next_actor_id is not None:
        payload['next_actor_id'] = next_actor_id
    if due_at is not None:
        payload['due_at'] = due_at
    row.setdefault('comments', []).append({
        'id': app_id, 'issue_id': row['id'], 'author': reviewer, 'created_at': iso(approved_at),
        'text': rw.PREFIX + canonical_bytes(payload).decode(),
    })
    return app_id


def append_review_request(row, requester, cid, reviewer, requested_at, req_id=None):
    req_id = req_id or ('rreq-' + row['id'] + '-' + reviewer)
    payload = {
        'schema_version': 1, 'operation': 'request-review', 'operation_id': 'op-' + req_id,
        'task': row['id'], 'previous': cid, 'contribution': cid,
        'reviewer': reviewer, 'summary': 'Please review.',
    }
    row.setdefault('comments', []).append({
        'id': req_id, 'issue_id': row['id'], 'author': requester, 'created_at': iso(requested_at),
        'text': rw.PREFIX + canonical_bytes(payload).decode(),
    })
    return req_id


class F1C3AllOutcomesTests(TeamHarness):
    """F1 (664r2-f1-c3-all-outcomes): one locked _agent_may_read re-check before ANY outcome."""

    def setUp(self):
        super().setUp()
        self.clock = [time.time()]
        self.service._now = lambda: self.clock[0]
        self.backend.review_workflow_writes = True
        self.claim(self.carl)
        self.beta = self.create_project(self.olive, 'BetaF1')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (self.beta, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        started = datetime.fromtimestamp(self.clock[0], tz=timezone.utc) - timedelta(hours=1)
        append_wait(self.backend.state['tasks'][self.task], self.ids['carl'], self.ids['vera'], started)

    def owed(self, token):
        return self.request('GET', '/v1/me/owed', token=token)

    def test_F1_waiting_read_non_403_http_error_with_demotion_is_dropped(self):
        real = self.backend.waiting_read

        def failing_and_demoting(project_id, principal, args, actor, scope):
            if project_id == self.beta:
                self.service.state['memberships'][self.beta].pop(self.ids['vera'], None)
                raise HttpError(503, 'unavailable', 'Backend temporarily unavailable')
            return real(project_id, principal, args, actor, scope)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=failing_and_demoting):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.task], [r['task'] for r in answer.data['items']])
        self.assertNotIn(self.beta, [e.get('project') for e in answer.data['unavailable']])
        self.assertTrue(answer.data['complete'])

    def test_F1_owed_snapshot_non_403_http_error_with_demotion_is_dropped(self):
        real = self.backend.owed_snapshot

        def failing_and_demoting(project_id, now, principal, actor):
            if project_id == self.beta:
                self.service.state['memberships'][self.beta].pop(self.ids['vera'], None)
                raise HttpError(503, 'unavailable', 'Snapshot unavailable')
            return real(project_id, now, principal, actor)

        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=failing_and_demoting):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.task], [r['task'] for r in answer.data['items']])
        self.assertNotIn(self.beta, [e.get('project') for e in answer.data['unavailable']])
        self.assertTrue(answer.data['complete'])

    def test_F1_unexpected_shape_with_demotion_is_dropped_for_both_halves(self):
        # Half 1: waiting_read returns a bad shape while membership is removed before the lock.
        real_w = self.backend.waiting_read

        def bad_wait(project_id, principal, args, actor, scope):
            if project_id == self.beta:
                self.service.state['memberships'][self.beta].pop(self.ids['vera'], None)
                return ['not-a-dict']
            return real_w(project_id, principal, args, actor, scope)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=bad_wait):
            ans1 = self.owed(self.vera)
        self.assertEqual(200, ans1.status, ans1.data)
        self.assertEqual([self.task], [r['task'] for r in ans1.data['items']])
        self.assertNotIn(self.beta, [e.get('project') for e in ans1.data['unavailable']])
        self.assertTrue(ans1.data['complete'])

        # Restore membership and test half 2: owed_snapshot returns a bad shape while demoting.
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (self.beta, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        real_n = self.backend.owed_snapshot

        def bad_named(project_id, now, principal, actor):
            if project_id == self.beta:
                self.service.state['memberships'][self.beta].pop(self.ids['vera'], None)
                return None
            return real_n(project_id, now, principal, actor)

        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=bad_named):
            ans2 = self.owed(self.vera)
        self.assertEqual(200, ans2.status, ans2.data)
        self.assertEqual([self.task], [r['task'] for r in ans2.data['items']])
        self.assertNotIn(self.beta, [e.get('project') for e in ans2.data['unavailable']])
        self.assertTrue(ans2.data['complete'])


class _EndpointWriteHarness(ServerHarness):
    """Minimal EndpointBackend harness supporting real HTTP checkpoint + review writers."""

    def setUp(self):
        self.tmp_path = Path(tempfile.mkdtemp(prefix='owed-r3-ep-'))
        self.addCleanup(shutil.rmtree, self.tmp_path, ignore_errors=True)
        self.ep_root = self.tmp_path / 'rt'
        (self.ep_root / 'bin').mkdir(parents=True)
        (self.ep_root / 'deployment.private.json').write_text(
            json.dumps({'password': 'x', 'operators': []}), encoding='utf-8')
        self.ep_rows = {}
        self._comment_seq = [0]

        self.store = Store(self.tmp_path / 'state.json')
        self.admin_user = Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store)
        self.clock = [datetime.now(timezone.utc).replace(microsecond=0).timestamp()]
        self.service._now = lambda: self.clock[0]
        self.backend = http_service.EndpointBackend(sys.executable, str(ROOT / 'endpoint.py'),
                                                    str(self.ep_root), service=self.service)
        self.backend.review_workflow_writes = True
        self.httpd = http_service.create_server(self.service, self.backend, host='127.0.0.1', port=0,
                                                max_body=self.max_body)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

        self.admin_tok = self.admin_token()
        self.ids = {}
        self.tokens = {}
        for name, pwd in (('olive', 'olive-password-1'), ('carl', 'carl-password-1'),
                          ('vera', 'vera-password-1')):
            uid = self.create_account(self.admin_tok, name, pwd)
            self.ids[name] = uid
            self.tokens[name] = self.login(name, pwd)[0]
        self.olive = self.tokens['olive']
        self.carl = self.tokens['carl']
        self.vera = self.tokens['vera']

        ep_rows = self.ep_rows
        ep_root = self.ep_root
        clock = self.clock
        comment_seq = self._comment_seq

        def fake_subprocess_run(argv, input=None, **kwargs):
            payload = json.loads(input)
            pid = payload.get('project')
            store_path = argv[argv.index('--authority-store') + 1]
            lock_path = argv[argv.index('--authority-lock') + 1]
            req_auth = '--require-authority' in argv
            cfg = http_authority.AuthorityConfig(store_path, lock_path)

            def fake_native_run(command, env=None, **opts):
                rest = list(command[command.index('--sandbox') + 1:])
                actor = ''
                if rest[:1] == ['--actor']:
                    actor = rest[1]
                    rest = rest[2:]
                rows = ep_rows.setdefault(pid, [])
                if rest[:2] == ['export', '--all']:
                    return _Completed('\n'.join(json.dumps(r) for r in rows) + ('\n' if rows else ''))
                if rest[:1] == ['show'] and len(rest) >= 2:
                    tid = rest[1]
                    found = [r for r in rows if r.get('id') == tid]
                    return _Completed(json.dumps(found) + '\n')
                if rest[:2] == ['comments', 'add'] and len(rest) >= 4:
                    tid = rest[2]
                    text = rest[3]
                    row = next((r for r in rows if r.get('id') == tid), None)
                    if row is None:
                        return _Completed('', returncode=1, stderr='task not found')
                    comment_seq[0] += 1
                    cid = 'c-%d' % comment_seq[0]
                    now_str = iso(datetime.fromtimestamp(clock[0], tz=timezone.utc))
                    rec = {'id': cid, 'issue_id': tid, 'author': actor, 'text': text, 'created_at': now_str}
                    row.setdefault('comments', []).append(rec)
                    row['updated_at'] = now_str
                    return _Completed(json.dumps(rec) + '\n')
                if rest[:1] == ['update'] and len(rest) >= 2:
                    tid = rest[1]
                    row = next((r for r in rows if r.get('id') == tid), None)
                    if row is not None:
                        if '--status' in rest:
                            row['status'] = rest[rest.index('--status') + 1]
                        if '--assignee' in rest:
                            row['assignee'] = rest[rest.index('--assignee') + 1]
                        return _Completed(json.dumps([row]) + '\n')
                return _Completed('[]\n')

            with mock.patch.object(endpoint.native, 'run', fake_native_run), \
                    mock.patch.object(endpoint.subprocess, 'run', fake_native_run):
                reply = endpoint.execute(ep_root, payload, authority_config=cfg, require_authority=req_auth)
            return _Completed(stdout=json.dumps(reply), returncode=0, stderr='')

        patcher = mock.patch.object(subprocess, 'run', fake_subprocess_run)
        patcher.start()
        self.addCleanup(patcher.stop)

        (self.ep_root / 'projects' / 'alpha' / '.beads').mkdir(parents=True, exist_ok=True)
        (self.ep_root / 'projects' / 'alpha' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.assertEqual(201, self.request('POST', '/v1/projects', {'project_id': 'alpha', 'name': 'Alpha'},
                                           token=self.admin_tok).status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/alpha/members/' + self.ids['olive'],
                                           {'role': 'owner'}, token=self.admin_tok).status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/alpha/members/' + self.ids['carl'],
                                           {'role': 'contributor'}, token=self.olive).status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/alpha/members/' + self.ids['vera'],
                                           {'role': 'coordinator'}, token=self.olive).status)
        self.service.store.save()


@POSIX
class F3RealHttpWritersParityTests(unittest.TestCase):
    """F3 (664r2-f3-same-facts-both-halves): real HTTP writers produce the same items and since on both backends."""

    def _run_inprocess_and_endpoint(self, scenario):
        # Run scenario on InProcessBackend
        inproc = TeamHarness('runTest')
        inproc.setUp()
        self.addCleanup(inproc.doCleanups)
        inproc.backend.review_workflow_writes = True

        # Run same scenario on EndpointBackend
        ep = _EndpointWriteHarness('runTest')
        ep.setUp()
        self.addCleanup(ep.doCleanups)

        base_dt = datetime.now(timezone.utc).replace(microsecond=0)
        return scenario(inproc, ep, base_dt)

    def test_F3_real_http_checkpoint_write_matches_across_both_backends(self):
        def scenario(inproc, ep, base_dt):
            t_cp = base_dt - timedelta(hours=1)
            inproc_clock = [t_cp.timestamp()]
            inproc.service._now = lambda: inproc_clock[0]
            inproc.claim(inproc.carl)
            inproc_cp = inproc.request(
                'POST', inproc.path('/tasks/%s/checkpoints' % inproc.task),
                {'summary': 'Waiting on coordinator',
                 'lane_state': {'schema_version': 1, 'task': inproc.task,
                                'state': 'waiting-on-coordinator', 'waiting_on': 'coordinator'}},
                token=inproc.carl,
            )
            self.assertEqual(201, inproc_cp.status, inproc_cp.data)

            ep.clock[0] = t_cp.timestamp()
            ep_task = 'alpha-cp'
            ep.ep_rows['alpha'] = [make_open_task(ep_task, ep.ids['carl'], t_cp - timedelta(hours=1))]
            ep_brief = ep.request('GET', '/v1/projects/alpha/tasks/%s/brief' % ep_task, token=ep.carl)
            self.assertEqual(200, ep_brief.status, ep_brief.data)
            ep_cp = ep.request(
                'POST', '/v1/projects/alpha/tasks/%s/checkpoints' % ep_task,
                {'previous': None, 'activity_cursor': ep_brief.data['activity_cursor'],
                 'intent': 'work', 'acceptance': 'done', 'next_action': 'wait',
                 'summary': 'Waiting on coordinator',
                 'lane_state': {'schema_version': 1, 'task': ep_task,
                                'state': 'waiting-on-coordinator', 'waiting_on': 'coordinator'}},
                token=ep.carl,
            )
            self.assertEqual(201, ep_cp.status, ep_cp.data)

            # Read at base_dt on both backends
            inproc_clock[0] = base_dt.timestamp()
            ep.clock[0] = base_dt.timestamp()
            inproc_ans = inproc.request('GET', '/v1/me/owed', token=inproc.olive)
            ep_ans = ep.request('GET', '/v1/me/owed', token=ep.olive)
            self.assertEqual(200, inproc_ans.status, inproc_ans.data)
            self.assertEqual(200, ep_ans.status, ep_ans.data)
            self.assertEqual(1, len(inproc_ans.data['items']), inproc_ans.data)
            self.assertEqual(1, len(ep_ans.data['items']), ep_ans.data)
            in_item = inproc_ans.data['items'][0]
            ep_item = ep_ans.data['items'][0]
            self.assertEqual(inproc.task, in_item['task'])
            self.assertEqual(ep_task, ep_item['task'])
            self.assertEqual(iso(t_cp), in_item['since'])
            self.assertEqual(in_item['since'], ep_item['since'])
            self.assertEqual(in_item['owed_by'], ep_item['owed_by'])
            self.assertEqual(in_item['waiting_on'], ep_item['waiting_on'])

        self._run_inprocess_and_endpoint(scenario)

    def test_F3_real_http_contribution_approval_and_later_checkpoint_match_across_both_backends(self):
        def scenario(inproc, ep, base_dt):
            t_contrib = base_dt - timedelta(hours=3)
            t_approve = base_dt - timedelta(hours=2)
            t_cp = base_dt - timedelta(hours=1)

            inproc_clock = [t_contrib.timestamp()]
            inproc.service._now = lambda: inproc_clock[0]
            inproc.claim(inproc.carl)
            in_c = inproc.contribute(inproc.carl)
            self.assertEqual(201, in_c.status, in_c.data)
            inproc_clock[0] = t_approve.timestamp()
            in_a = inproc.review(inproc.olive, 'approve', contribution=in_c.data['contribution']['id'],
                                 summary='Approved for integration.')
            self.assertEqual(201, in_a.status, in_a.data)

            ep.clock[0] = t_contrib.timestamp()
            ep_task = 'alpha-app'
            ep.ep_rows['alpha'] = [make_open_task(ep_task, ep.ids['carl'], t_contrib - timedelta(hours=1))]
            ep_c = ep.request(
                'POST', '/v1/projects/alpha/tasks/%s/reviews' % ep_task,
                {'operation': 'contribute', 'operation_id': 'op-ep-c1', 'previous': None,
                 'repository': 'ssh://git/example', 'commit': 'c' * 40, 'base_commit': 'b' * 40,
                 'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'd' * 64},
                 'summary': 'Delivered', 'supersedes': None},
                token=ep.carl,
            )
            self.assertEqual(201, ep_c.status, ep_c.data)
            ep_cid = ep_c.data['comment_id']
            ep.clock[0] = t_approve.timestamp()
            ep_a = ep.request(
                'POST', '/v1/projects/alpha/tasks/%s/reviews' % ep_task,
                {'operation': 'approve', 'operation_id': 'op-ep-a1', 'previous': ep_cid,
                 'contribution': ep_cid, 'summary': 'Approved for integration.'},
                token=ep.olive,
            )
            self.assertEqual(201, ep_a.status, ep_a.data)

            # Check after approval alone: both backends list the approval wait with since == t_approve.
            inproc_clock[0] = base_dt.timestamp()
            ep.clock[0] = base_dt.timestamp()
            in_ans1 = inproc.request('GET', '/v1/me/owed', token=inproc.olive)
            ep_ans1 = ep.request('GET', '/v1/me/owed', token=ep.olive)
            self.assertEqual(200, in_ans1.status, in_ans1.data)
            self.assertEqual(200, ep_ans1.status, ep_ans1.data)
            self.assertEqual(1, len(in_ans1.data['items']), in_ans1.data)
            self.assertEqual(1, len(ep_ans1.data['items']), ep_ans1.data)
            self.assertEqual(iso(t_approve), in_ans1.data['items'][0]['since'])
            self.assertEqual(iso(t_approve), ep_ans1.data['items'][0]['since'])

            # Now write a later coordinator checkpoint at t_cp (1h after approval):
            # both backends merge the approval + checkpoint and keep the earlier approval since!
            inproc_clock[0] = t_cp.timestamp()
            in_cp = inproc.request(
                'POST', inproc.path('/tasks/%s/checkpoints' % inproc.task),
                {'summary': 'Still waiting on coordinator after approval',
                 'lane_state': {'schema_version': 1, 'task': inproc.task,
                                'state': 'waiting-on-coordinator', 'waiting_on': 'coordinator'}},
                token=inproc.carl,
            )
            self.assertEqual(201, in_cp.status, in_cp.data)

            ep.clock[0] = t_cp.timestamp()
            ep_brief2 = ep.request('GET', '/v1/projects/alpha/tasks/%s/brief' % ep_task, token=ep.carl)
            self.assertEqual(200, ep_brief2.status, ep_brief2.data)
            ep_cp = ep.request(
                'POST', '/v1/projects/alpha/tasks/%s/checkpoints' % ep_task,
                {'previous': None, 'activity_cursor': ep_brief2.data['activity_cursor'],
                 'intent': 'work', 'acceptance': 'done', 'next_action': 'wait',
                 'summary': 'Still waiting on coordinator after approval',
                 'lane_state': {'schema_version': 1, 'task': ep_task,
                                'state': 'waiting-on-coordinator', 'waiting_on': 'coordinator'}},
                token=ep.carl,
            )
            self.assertEqual(201, ep_cp.status, ep_cp.data)

            inproc_clock[0] = base_dt.timestamp()
            ep.clock[0] = base_dt.timestamp()
            in_ans2 = inproc.request('GET', '/v1/me/owed', token=inproc.olive)
            ep_ans2 = ep.request('GET', '/v1/me/owed', token=ep.olive)
            self.assertEqual(200, in_ans2.status, in_ans2.data)
            self.assertEqual(200, ep_ans2.status, ep_ans2.data)
            self.assertEqual(1, len(in_ans2.data['items']), in_ans2.data)
            self.assertEqual(1, len(ep_ans2.data['items']), ep_ans2.data)
            self.assertEqual(iso(t_approve), in_ans2.data['items'][0]['since'])
            self.assertEqual(iso(t_approve), ep_ans2.data['items'][0]['since'])
            self.assertEqual(7200, in_ans2.data['items'][0]['age_seconds'])
            self.assertLessEqual(abs(in_ans2.data['items'][0]['age_seconds'] - ep_ans2.data['items'][0]['age_seconds']), 5)

        self._run_inprocess_and_endpoint(scenario)


class F4ActorThroughMergesTests(unittest.TestCase):
    """F4 (664r2-f4-actor-through-merges): waiting_on_actor survives both merges and governs competing episodes."""

    def test_F4_approval_then_checkpoint_naming_coord_b_is_not_owed_to_coord_a_and_owed_to_b(self):
        now = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)
        row = make_open_task('t-app-merge', 'worker-a', now - timedelta(hours=5))
        cid = append_contribution(row, 'worker-a', now - timedelta(hours=4))
        append_approval(row, 'coord-a', cid, now - timedelta(hours=3))
        append_wait(row, 'worker-a', 'coordinator', now - timedelta(hours=2),
                    waiting_on_actor='coord-b', suffix='after-app')

        ops = ['coord-a', 'coord-b']
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        owed_a = work.owed([row], 'coord-a', reg, ['--json'], operators=ops, project='alpha', now=now)
        owed_b = work.owed([row], 'coord-b', reg, ['--json'], operators=ops, project='alpha', now=now)

        self.assertEqual([], owed_a['items'])
        self.assertEqual(['t-app-merge'], [i['task'] for i in owed_b['items']])
        self.assertEqual('waiting_on_actor', owed_b['items'][0]['owed_by'])
        self.assertEqual(iso(now - timedelta(hours=3)), owed_b['items'][0]['since'])

    def test_F4_delivery_awaiting_review_merge_and_competing_invitation_honors_waiting_on_actor(self):
        now = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)
        row = make_open_task('t-rev-merge', 'worker-a', now - timedelta(hours=5))
        cid = append_contribution(row, 'worker-a', now - timedelta(hours=4))
        # Invitation names rev-a, creating a competing review-request episode.
        append_review_request(row, 'coord-a', cid, 'rev-a', now - timedelta(hours=3))
        # Later checkpoint names rev-b via waiting_on_actor on waiting_on='reviewer'.
        append_wait(row, 'worker-a', 'reviewer', now - timedelta(hours=2),
                    state='waiting-on-review', waiting_on_actor='rev-b', suffix='rev-b')

        ops = ['coord-a']
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        owed_rev_a = work.owed([row], 'rev-a', reg, ['--json'], operators=ops, lanes_scope='own',
                               project='alpha', now=now)
        owed_rev_b = work.owed([row], 'rev-b', reg, ['--json'], operators=ops, lanes_scope='own',
                               project='alpha', now=now)

        self.assertEqual([], owed_rev_a['items'])
        self.assertEqual(['t-rev-merge'], [i['task'] for i in owed_rev_b['items']])
        self.assertEqual('waiting_on_actor', owed_rev_b['items'][0]['owed_by'])

    def test_F4_approval_then_direct_actor_id_checkpoint_suppresses_other_coordinator(self):
        now = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)
        row = make_open_task('t-direct-actor', 'worker-a', now - timedelta(hours=5))
        cid = append_contribution(row, 'worker-a', now - timedelta(hours=4))
        append_approval(row, 'coord-a', cid, now - timedelta(hours=3))
        # Explicit actor-id lane wait (unmerged competing episode with delivery-awaiting-integration).
        append_wait(row, 'worker-a', 'coord-b', now - timedelta(hours=1), suffix='direct-b')

        ops = ['coord-a', 'coord-b']
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        owed_a = work.owed([row], 'coord-a', reg, ['--json'], operators=ops, project='alpha', now=now)
        owed_b = work.owed([row], 'coord-b', reg, ['--json'], operators=ops, project='alpha', now=now)

        self.assertEqual([], owed_a['items'])
        self.assertEqual(['t-direct-actor'], [i['task'] for i in owed_b['items']])
        self.assertEqual('wait', owed_b['items'][0]['owed_by'])


class F5OneRowPerTaskTests(TeamHarness):
    """F5 (664r2-f5-one-row-per-task): consolidate multiple wait episodes and overlapping HTTP reads."""

    def test_F5_delivery_and_review_invitation_consolidate_to_one_row_with_earlier_since(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        t_deliv = datetime(2026, 12, 14, 9, 0, 0, tzinfo=timezone.utc)
        t_inv = datetime(2026, 12, 14, 9, 5, 0, tzinfo=timezone.utc)
        row = make_open_task('t-dup-ep', 'worker-a', t_deliv - timedelta(hours=1))
        cid = append_contribution(row, 'worker-a', t_deliv)
        append_review_request(row, 'coord-a', cid, 'rev-a', t_inv)

        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        out = work.owed([row], 'rev-a', reg, ['--json'], operators=['coord-a'], lanes_scope='all',
                        project='alpha', now=now)
        self.assertEqual(['t-dup-ep'], [item['task'] for item in out['items']])
        self.assertEqual(iso(t_deliv), out['items'][0]['since'])

    def test_F5_overlap_between_two_http_reads_consolidates_with_lane_precedence_and_earliest_due(self):
        self.clock = [datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc).timestamp()]
        self.service._now = lambda: self.clock[0]
        self.claim(self.carl)
        started = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
        append_wait(self.backend.state['tasks'][self.task], self.ids['carl'], self.ids['vera'], started,
                    expect_by='2026-12-14T14:00:00Z')

        # Simulate a concurrent state between the two separate HTTP reads where owed_snapshot also returns the task.
        def overlapping_named(project_id, now, principal, actor):
            return {
                'items': [{
                    'task': self.task, 'owed_by': 'named_move', 'waiting_on': None,
                    'source': 'req-overlap', 'since': '2026-12-14T08:00:00Z',
                    'due_at': '2026-12-14T11:00:00Z',
                }],
                'named_due': {self.task: '2026-12-14T11:00:00Z'},
                'unreadable': [],
            }

        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=overlapping_named):
            answer = self.request('GET', '/v1/me/owed', token=self.vera)
        self.assertEqual(200, answer.status, answer.data)
        rows = [r for r in answer.data['items'] if r['task'] == self.task]
        self.assertEqual(1, len(rows), rows)
        self.assertEqual('wait', rows[0]['owed_by'])
        self.assertEqual('2026-12-14T10:00:00Z', rows[0]['since'])
        self.assertEqual('2026-12-14T11:00:00Z', rows[0]['due_at'])
        self.assertTrue(rows[0]['overdue'])


class F6StaleWaitsTests(TeamHarness):
    """F6 (664r2-f6-stale-waits): stale waits included oldest-first; truncated/complete honest."""

    def test_F6_15_day_old_stale_wait_is_listed_first_on_both_transports(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        self.clock = [now.timestamp()]
        self.service._now = lambda: self.clock[0]
        self.claim(self.carl)
        fresh_task = self.create_task(self.olive, self.project, 'Fresh task').data['id']
        self.assertEqual(200, self.request('POST', self.path('/tasks/%s/claim' % fresh_task), {},
                                           token=self.carl).status)
        stale_start = now - timedelta(days=15)
        fresh_start = now - timedelta(hours=2)
        append_wait(self.backend.state['tasks'][self.task], self.ids['carl'], 'coordinator', stale_start,
                    suffix='stale')
        append_wait(self.backend.state['tasks'][fresh_task], self.ids['carl'], 'coordinator', fresh_start,
                    suffix='fresh')

        # HTTP transport
        http_ans = self.request('GET', '/v1/me/owed', token=self.olive)
        self.assertEqual(200, http_ans.status, http_ans.data)
        self.assertEqual([self.task, fresh_task], [r['task'] for r in http_ans.data['items']])
        self.assertFalse(http_ans.data['truncated'])
        self.assertTrue(http_ans.data['complete'])

        # CLI / canonical transport (work.owed)
        t_stale = make_open_task('t-15d', 'worker-a', stale_start - timedelta(hours=1))
        append_wait(t_stale, 'worker-a', 'coordinator', stale_start, suffix='stale')
        t_fresh = make_open_task('t-2h', 'worker-a', fresh_start - timedelta(hours=1))
        append_wait(t_fresh, 'worker-a', 'coordinator', fresh_start, suffix='fresh')
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        cli_ans = work.owed([t_fresh, t_stale], 'coord-a', reg, ['--json'], operators=['coord-a'],
                            project='alpha', now=now)
        self.assertEqual(['t-15d', 't-2h'], [r['task'] for r in cli_ans['items']])
        self.assertFalse(cli_ans['truncated'])
        self.assertTrue(cli_ans['complete'])

    def test_F6_uncovered_stale_page_or_aged_out_waits_marks_truncated_and_incomplete(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        # Case A: stale page does not cover stale_count
        wread_stale_partial = {
            'items': [], 'total': 0, 'next_offset': None,
            'stale': [{'task': 't-1', 'waiting_on': 'coordinator', 'episode_id': 'ep-1',
                       'started_at': '2026-11-20T00:00:00Z', 'age_seconds': 2000000,
                       'expect_by': '2026-11-20T04:00:00Z', 'overdue': True}],
            'stale_count': 2, 'stale_next_offset': 1, 'aged_out_count': 0,
            'unreadable': [], 'unreadable_tasks': [],
        }
        named_empty = {'items': [], 'named_due': {}, 'unreadable': []}
        entries, _unr, truncated = work.merge_owed_project('alpha', now, wread_stale_partial, named_empty)
        self.assertEqual(['t-1'], [e['task'] for e in entries])
        self.assertTrue(truncated)

        # Case B: configured waiting_max_age_hours drops a 15-day-old wait (aged_out_count > 0)
        with tempfile.TemporaryDirectory(prefix='owed-f6-age-') as tmp:
            jdir = Path(tmp)
            (jdir / '.escalation-config.json').write_text(
                json.dumps({'waiting_max_age_hours': 168}), encoding='utf-8')
            t_old = make_open_task('t-aged', 'worker-a', now - timedelta(days=16))
            append_wait(t_old, 'worker-a', 'coordinator', now - timedelta(days=15), suffix='aged')
            reg = {'schema_version': 1, 'records': {}, 'owners': {}}
            cli_ans = work.owed([t_old], 'coord-a', reg, ['--json'], operators=['coord-a'],
                                journal=jdir, project='alpha', now=now)
            self.assertTrue(cli_ans['truncated'])
            self.assertFalse(cli_ans['complete'])


class F2AdvisoriesAndF7OverdueTests(TeamHarness):
    """F2 (tolerant-replay advisories) and F7 (overdue from effective due_at)."""

    def test_F2_tolerant_replay_advisory_is_carried_while_recovered_task_remains_listed(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        self.clock = [now.timestamp()]
        self.service._now = lambda: self.clock[0]
        self.claim(self.carl)
        row = self.backend.state['tasks'][self.task]
        append_wait(row, self.ids['carl'], 'coordinator', now - timedelta(hours=2), suffix='rec')
        # A comment with a non-ISO created_at triggers strict failure + tolerant replay success (H2a).
        row['comments'].append({'id': 'c-bad-ts', 'issue_id': self.task, 'author': self.ids['vera'],
                                'text': 'note', 'created_at': 'not-a-timestamp'})

        # HTTP transport
        http_ans = self.request('GET', '/v1/me/owed', token=self.olive)
        self.assertEqual(200, http_ans.status, http_ans.data)
        self.assertEqual([self.task], [r['task'] for r in http_ans.data['items']])
        self.assertFalse(http_ans.data['complete'])
        adv = [e for e in http_ans.data['unavailable']
               if e.get('project') == self.project and e.get('reason') == 'unreadable_tasks']
        self.assertEqual(1, len(adv), http_ans.data['unavailable'])
        self.assertEqual([self.task], [t['task'] for t in adv[0]['tasks']])
        self.assertEqual({'task', 'reason'}, set(adv[0]['tasks'][0].keys()))

        # CLI / canonical transport (work.owed)
        t_rec = make_open_task('t-rec', 'worker-a', now - timedelta(hours=3))
        append_wait(t_rec, 'worker-a', 'coordinator', now - timedelta(hours=2), suffix='rec')
        t_rec['comments'].append({'id': 'c-bad-ts', 'issue_id': 't-rec', 'author': 'other',
                                  'text': 'note', 'created_at': 'not-a-timestamp'})
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        cli_ans = work.owed([t_rec], 'coord-a', reg, ['--json'], operators=['coord-a'],
                            project='alpha', now=now)
        self.assertEqual(['t-rec'], [r['task'] for r in cli_ans['items']])
        self.assertFalse(cli_ans['complete'])
        self.assertEqual(1, len(cli_ans['unavailable']))
        self.assertEqual([{'task': 't-rec', 'reason': 't-rec comment c-bad-ts: created_at is not ISO-8601'}],
                         cli_ans['unavailable'][0]['tasks'])

    def test_F2_named_reader_tolerant_advisory_is_scoped_and_carried_in_merge(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        t_rec = make_open_task('t-rec-scope', 'worker-a', now - timedelta(hours=3))
        append_wait(t_rec, 'worker-a', 'coordinator', now - timedelta(hours=2), suffix='rec')
        t_rec['comments'].append({'id': 'c-bad-ts', 'issue_id': 't-rec-scope', 'author': 'other',
                                  'text': 'note', 'created_at': 'not-a-timestamp'})
        # Coordinator sees the scoped tolerant-recovery advisory in owed_snapshot_rows.
        snap_coord = work.owed_snapshot_rows([t_rec], 'coord-a', 'alpha', now, operators=['coord-a'])
        self.assertEqual([{'task': 't-rec-scope', 'reason': 't-rec-scope comment c-bad-ts: created_at is not ISO-8601'}],
                         snap_coord.get('unreadable_tasks'))
        # Unrelated outsider (not coordinator, not holder, not owed) does not get the scoped advisory.
        snap_out = work.owed_snapshot_rows([t_rec], 'outsider', 'alpha', now, operators=['coord-a'])
        self.assertEqual([], snap_out.get('unreadable_tasks'))
        # merge_owed_project carries named['unreadable_tasks'] even when wread reports none.
        _entries, unr, _trunc = work.merge_owed_project(
            'alpha', now,
            {'items': [], 'total': 0, 'unreadable': [], 'unreadable_tasks': []},
            snap_coord,
        )
        self.assertEqual([{'task': 't-rec-scope', 'reason': 't-rec-scope comment c-bad-ts: created_at is not ISO-8601'}],
                         unr)

    def test_F7_overdue_uses_effective_due_at_and_keeps_unknown_start_overdue(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        wait_start = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
        move_due = '2026-12-14T11:00:00Z'

        # End-to-end canonical path: 10:00 wait expecting 14:00 (default +4h) + request-changes due 11:00, at 12:00.
        row = make_open_task('t-eff-due', 'worker-a', wait_start - timedelta(hours=2))
        append_request_changes(row, 'worker-a', 'coord-a', wait_start - timedelta(hours=1),
                               next_actor_id='worker-a', due_at=move_due)
        append_wait(row, 'worker-a', 'worker-a', wait_start, suffix='eff-due')
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        cli_ans = work.owed([row], 'worker-a', reg, ['--json'], operators=['coord-a'],
                            lanes_scope='own', project='alpha', now=now)
        self.assertEqual(['t-eff-due'], [i['task'] for i in cli_ans['items']])
        self.assertEqual(move_due, cli_ans['items'][0]['due_at'])
        self.assertTrue(cli_ans['items'][0]['overdue'])

        # Unknown-start handling is preserved: started_at=None stays overdue=True even with no due_at.
        entries, _unr, _trunc = work.merge_owed_project(
            'alpha', now,
            {'items': [], 'total': 0, 'stale': [{
                'task': 't-unknown', 'waiting_on': 'coordinator', 'episode_id': 'ep-unk',
                'started_at': None, 'age_seconds': None, 'expect_by': None,
                'timestamp_unparseable': True, 'overdue': True,
            }], 'stale_count': 1, 'unreadable': []},
            {'items': [], 'named_due': {}, 'unreadable': []},
        )
        self.assertEqual(1, len(entries))
        self.assertTrue(entries[0]['overdue'])
        self.assertIsNone(entries[0]['age_seconds'])


class F8OwedByActorTests(TeamHarness):
    """F8 (664r2-f8-owed-by-actor): emit owed_by='waiting_on_actor' when waiting_on_actor names caller."""

    def test_F8_owed_by_is_waiting_on_actor_when_field_names_caller_and_wait_otherwise(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        self.clock = [now.timestamp()]
        self.service._now = lambda: self.clock[0]
        self.claim(self.carl)
        second = self.create_task(self.olive, self.project, 'Direct actor wait').data['id']
        self.assertEqual(200, self.request('POST', self.path('/tasks/%s/claim' % second), {},
                                           token=self.carl).status)
        append_wait(self.backend.state['tasks'][self.task], self.ids['carl'], 'coordinator',
                    now - timedelta(hours=2), waiting_on_actor=self.ids['olive'], suffix='actor')
        append_wait(self.backend.state['tasks'][second], self.ids['carl'], self.ids['olive'],
                    now - timedelta(hours=1), suffix='direct')

        http_ans = self.request('GET', '/v1/me/owed', token=self.olive)
        self.assertEqual(200, http_ans.status, http_ans.data)
        by_task = {r['task']: r['owed_by'] for r in http_ans.data['items']}
        self.assertEqual('waiting_on_actor', by_task[self.task])
        self.assertEqual('wait', by_task[second])

        # Also verify CLI work.owed
        t_actor = make_open_task('t-actor', 'worker-a', now - timedelta(hours=3))
        append_wait(t_actor, 'worker-a', 'coordinator', now - timedelta(hours=2),
                    waiting_on_actor='coord-a', suffix='a')
        t_role = make_open_task('t-role', 'worker-a', now - timedelta(hours=3))
        append_wait(t_role, 'worker-a', 'coordinator', now - timedelta(hours=1), suffix='r')
        reg = {'schema_version': 1, 'records': {}, 'owners': {}}
        cli_ans = work.owed([t_actor, t_role], 'coord-a', reg, ['--json'], operators=['coord-a'],
                            project='alpha', now=now)
        cli_by_task = {r['task']: r['owed_by'] for r in cli_ans['items']}
        self.assertEqual('waiting_on_actor', cli_by_task['t-actor'])
        self.assertEqual('wait', cli_by_task['t-role'])


if __name__ == '__main__':
    unittest.main()
