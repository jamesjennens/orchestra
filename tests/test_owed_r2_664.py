"""kittrial-5bb.664 (B) r2: endpoint owed read, client.py owed action, and unreadable-task surfacing.

Continues from b1 (5edd0c6f) without editing tests/test_owed_664.py:
- PM decision (a): EndpointBackend.owed_snapshot (GET /v1/me/owed on an endpoint-backed service)
  and client.py `owed` in CLIENT_ACTIONS + help table, parsed like `work`.
- PM decision (b): unreadable-task list surfaced as a visible per-project reason in `unavailable`
  with `complete: false` (never silently dropped, never leaked after demotion).
- Condition C3: in-lock authority re-check exercised on BOTH halves on the endpoint backend too.
- Condition C5: every test here fails on 5edd0c6f.
Fixtures only. POSIX-only endpoint classes skip where fcntl is unavailable (Windows).
"""
import io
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

import client
import http_authority
import http_service
import lane_state
import review_workflow as rw
import waits
import work
from http_auth import Service, Store
from requirements import canonical_bytes
from test_http_service import ADMIN, ADMIN_PASSWORD, ServerHarness
from test_http_web import TeamHarness

try:
    import endpoint
except ModuleNotFoundError as error:  # fcntl: the endpoint is POSIX only (Windows skips endpoint classes)
    if error.name != 'fcntl' and sys.modules.get('endpoint', error) is not None:  # None: a test blocks it
        raise
    endpoint = None

POSIX = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')


def iso(when):
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def make_open_task(task_id, assignee, created_at):
    return {
        'id': task_id,
        'title': 'Synthetic ' + task_id,
        'issue_type': 'task',
        'status': 'in_progress',
        'assignee': assignee,
        'labels': [],
        'comments': [],
        'created_by': assignee,
        'created_at': iso(created_at),
    }


def append_wait(row, holder, waiting_on, started, state='waiting-on-coordinator', expect_by=None,
                waiting_on_actor=None, suffix='1'):
    cp_id = 'cp-%s-%s' % (row['id'], suffix)
    cp_payload = {
        'schema_version': 1, 'task': row['id'], 'intent': 'work', 'summary': 'waiting',
        'next_action': 'wait', 'acceptance': 'done', 'open_items': [], 'previous': None,
    }
    lane = {
        'schema_version': 1, 'task': row['id'], 'checkpoint': cp_id, 'state': state,
        'waiting_on': waiting_on,
    }
    if expect_by is not None:
        lane['expect_by'] = expect_by
    if waiting_on_actor is not None:
        lane['waiting_on_actor'] = waiting_on_actor
    comments = row.setdefault('comments', [])
    comments.append({
        'id': cp_id, 'issue_id': row['id'], 'author': holder, 'created_at': iso(started),
        'text': 'Kind: task-checkpoint-v1\n' + canonical_bytes(cp_payload).decode(),
    })
    comments.append({
        'id': 'ls-%s-%s' % (row['id'], suffix), 'issue_id': row['id'], 'author': holder,
        'created_at': iso(started + timedelta(seconds=1)),
        'text': lane_state.PREFIX + canonical_bytes(lane).decode(),
    })


def append_request_changes(row, assignee, reviewer, delivered_at, next_actor_id, due_at=None):
    cid = 'contrib-' + row['id']
    contrib = {
        'schema_version': 1, 'operation': 'contribute', 'operation_id': 'op-' + cid,
        'task': row['id'], 'previous': None, 'repository': 'ssh://git/example',
        'commit': 'a' * 40, 'base_commit': 'b' * 40,
        'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'c' * 64},
        'summary': 'Delivered', 'supersedes': None,
    }
    row['comments'].append({
        'id': cid, 'issue_id': row['id'], 'author': assignee, 'created_at': iso(delivered_at),
        'text': rw.PREFIX + canonical_bytes(contrib).decode(),
    })
    req_id = 'req-' + row['id']
    req = {
        'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'op-' + req_id,
        'task': row['id'], 'previous': cid, 'contribution': cid,
        'items': [{'id': 'fix', 'text': 'Fix.'}],
        'next_actor_id': next_actor_id,
    }
    if due_at is not None:
        req['due_at'] = due_at
    row['comments'].append({
        'id': req_id, 'issue_id': row['id'], 'author': reviewer,
        'created_at': iso(delivered_at + timedelta(minutes=1)),
        'text': rw.PREFIX + canonical_bytes(req).decode(),
    })


class UnreadableTaskSurfacingInProcess(TeamHarness):
    """PM decision (b): unreadable tasks from owed_snapshot are surfaced, never silently dropped."""

    def setUp(self):
        super().setUp()
        self.clock = [time.time()]
        self.service._now = lambda: self.clock[0]
        self.backend.review_workflow_writes = True
        self.claim(self.carl)

    def wait(self, waiting_on, task=None, hours_ago=1):
        task = task or self.task
        started = datetime.fromtimestamp(self.clock[0], tz=timezone.utc) - timedelta(hours=hours_ago)
        append_wait(self.backend.state['tasks'][task], self.ids['carl'], waiting_on, started,
                    suffix=str(hours_ago))

    def owed(self, token, query=''):
        return self.request('GET', '/v1/me/owed' + query, token=token)

    def test_T4b_unreadable_task_is_surfaced_in_unavailable_and_marks_incomplete(self):
        bad = self.create_task(self.olive, self.project, 'Damaged task').data['id']
        self.assertEqual(200, self.request('POST', self.path('/tasks/%s/claim' % bad), {},
                                           token=self.carl).status)
        self.wait(self.ids['vera'])
        self.wait(self.ids['vera'], task=bad)
        real = waits._task_episodes_and_waits

        def failing(row, *args, **kwargs):
            if row.get('id') == bad:
                raise ValueError('unreadable even tolerantly')
            return real(row, *args, **kwargs)

        with mock.patch.object(waits, '_task_episodes_and_waits', side_effect=failing):
            answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.task], [row['task'] for row in answer.data['items']])
        self.assertFalse(answer.data['complete'])
        reasons = [entry for entry in answer.data['unavailable']
                   if entry.get('project') == self.project and entry.get('reason') == 'unreadable_tasks']
        self.assertEqual(1, len(reasons), answer.data['unavailable'])
        named_tasks = [t['task'] for t in reasons[0].get('tasks', [])]
        self.assertEqual([bad], named_tasks)
        self.assertTrue(all(t.get('reason') for t in reasons[0]['tasks']))
        # Plan 4.1: no titles or note text in the response.
        self.assertTrue(all('title' not in t for t in reasons[0]['tasks']))

    def test_T4c_unreadable_task_not_leaked_when_caller_demoted_before_in_lock_recheck(self):
        beta = self.create_project(self.olive, 'BetaUnreadable')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (beta, self.ids['vera']),
                                           {'role': 'viewer'}, token=self.olive).status)
        self.wait(self.ids['vera'])
        real = self.backend.owed_snapshot

        def unreadable_beta(project_id, now, principal, actor):
            found = real(project_id, now, principal, actor)
            if project_id == beta:
                return {'items': [], 'named_due': {}, 'unreadable': [{'task': 'beta-bad', 'reason': 'corrupt'}]}
            return found

        # Control: while vera still reads beta, the unreadable task IS surfaced.
        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=unreadable_beta):
            control = self.owed(self.vera)
        self.assertEqual(200, control.status, control.data)
        self.assertFalse(control.data['complete'])
        self.assertIn(beta, [e.get('project') for e in control.data['unavailable']])

        # Demotion before the in-lock re-check: beta must contribute NOTHING (not even unavailable).
        def demoting(project_id, now, principal, actor):
            found = unreadable_beta(project_id, now, principal, actor)
            if project_id == beta:
                self.service.state['memberships'][beta].pop(self.ids['vera'], None)
            return found

        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=demoting):
            after = self.owed(self.vera)
        self.assertEqual(200, after.status, after.data)
        self.assertEqual([self.task], [row['task'] for row in after.data['items']])
        self.assertNotIn(beta, [e.get('project') for e in after.data['unavailable']])
        self.assertTrue(after.data['complete'])


class ClientOwedActionTests(unittest.TestCase):
    """PM decision (a): client.py `owed` in CLIENT_ACTIONS and help table, parsed like `work`."""

    def test_owed_is_in_client_actions_and_help_table(self):
        self.assertIn('owed', client.CLIENT_ACTIONS)
        self.assertIn('owed', client.contributor_command_names())
        self.assertIn('owed', client.contributor_help_text())
        self.assertIn('--actor', client.VALUE_OPTIONS)
        help_text = client.contributor_command_help('owed')
        self.assertTrue(help_text.startswith('usage: owed '), help_text)
        self.assertIn('--actor', help_text)

    def test_client_dispatches_owed_like_work(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.json'
            config.write_text('{}', encoding='utf-8')
            payload = json.dumps({'actor': 'alice/session', 'items': [], 'unavailable': [],
                                  'truncated': False, 'complete': True, 'next_cursor': None}) + '\n'
            with mock.patch.object(sys, 'argv', ['client.py', '--config', str(config),
                                                 '--project', 'example', '--actor', 'alice/session',
                                                 '--', 'owed', '--actor', 'alice/session', '--json']), \
                    mock.patch.object(client, 'request',
                                      return_value={'stdout': payload, 'stderr': '', 'returncode': 0}) as req, \
                    mock.patch('sys.stdout', new_callable=io.StringIO) as out, \
                    mock.patch('sys.stderr', new_callable=io.StringIO) as err:
                code = client.main()
        self.assertEqual(0, code, err.getvalue())
        self.assertEqual('', err.getvalue())
        self.assertEqual(json.loads(payload), json.loads(out.getvalue()))
        self.assertTrue(req.called)
        self.assertEqual(['--actor', 'alice/session', '--json'], req.call_args.args[3])
        self.assertEqual('owed', req.call_args.args[4])

    def test_client_owed_static_help_matches_work_help_payload(self):
        payload = work.help_payload('owed')
        self.assertTrue(payload['usage'].startswith('owed '), payload)
        self.assertEqual('usage: ' + payload['usage'],
                         client.contributor_command_help('owed').splitlines()[0])
        self.assertEqual(client.VALUE_OPTIONS, work.VALUE_OPTIONS)


class _Completed:
    def __init__(self, stdout='', returncode=0, stderr=''):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


@POSIX
class EndpointOwedActionTests(unittest.TestCase):
    """PM decision (a) & (b): endpoint `owed` action (shared lock, Q1/Q3/Q4/Q5/Q6, unreadable)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='owed-ep-cli-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'rt'
        self.project = 'alpha'
        (self.root / 'projects' / self.project / '.beads').mkdir(parents=True)
        (self.root / 'projects' / self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (self.root / 'bin').mkdir()
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'password': 'x', 'operators': ['ops-owner']}), encoding='utf-8')
        self.rows = []

        def fake_native_run(command, env=None, **options):
            rest = list(command[command.index('--sandbox') + 1:])
            if rest[:1] == ['--actor']:
                rest = rest[2:]
            if rest[:2] == ['export', '--all']:
                return _Completed('\n'.join(json.dumps(r) for r in self.rows) + ('\n' if self.rows else ''))
            return _Completed('[]\n')

        for target in (endpoint.native, endpoint.subprocess):
            patcher = mock.patch.object(target, 'run', fake_native_run)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_endpoint_tables_and_shared_lock_include_owed(self):
        self.assertIn('owed', endpoint.CLIENT_ACTIONS)
        self.assertEqual(client.CONTRIBUTOR_COMMANDS, endpoint.CONTRIBUTOR_COMMANDS)
        self.assertTrue(endpoint.coordination_lock_shared({'action': 'owed', 'args': []}))

    def test_endpoint_owed_lists_both_halves_enforces_Q1_and_refuses_other_actor_Q6(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        # Task 1: named move to worker-a, not overdue (future due_at), oldest timestamp (3h ago).
        t_named = make_open_task('alpha-named', 'worker-a', now - timedelta(hours=4))
        append_request_changes(t_named, 'worker-a', 'ops-owner', now - timedelta(hours=3),
                               next_actor_id='worker-a', due_at=iso(now + timedelta(hours=2)))
        # Task 2: open wait on worker-a, started more recently (1h ago).
        t_wait = make_open_task('alpha-wait', 'worker-b', now - timedelta(hours=2))
        append_wait(t_wait, 'worker-b', 'worker-a', now - timedelta(hours=1),
                    expect_by=iso(now + timedelta(hours=3)))
        # Task 3: named move to worker-a, overridden by open lane state naming ops-owner (Q1).
        t_override = make_open_task('alpha-override', 'worker-a', now - timedelta(hours=5))
        append_request_changes(t_override, 'worker-a', 'ops-owner', now - timedelta(hours=4),
                               next_actor_id='worker-a')
        append_wait(t_override, 'worker-a', 'ops-owner', now - timedelta(minutes=30))
        self.rows = [t_named, t_wait, t_override]

        reply = endpoint.execute(self.root, {
            'project': self.project, 'actor': 'worker-a', 'action': 'owed',
            'args': ['--actor', 'worker-a', '--json'],
        })
        self.assertEqual(0, reply['returncode'], reply)
        body = json.loads(reply['stdout'])
        self.assertEqual('worker-a', body['actor'])
        self.assertEqual(['alpha-named', 'alpha-wait'], [item['task'] for item in body['items']])
        self.assertEqual(['named_move', 'wait'], [item['owed_by'] for item in body['items']])
        self.assertFalse(body['items'][0]['overdue'])
        self.assertTrue(body['complete'])
        self.assertEqual([], body['unavailable'])

        # Q6 (T9): another actor is refused.
        with self.assertRaisesRegex(ValueError, 'caller'):
            endpoint.execute(self.root, {
                'project': self.project, 'actor': 'worker-a', 'action': 'owed',
                'args': ['--actor', 'ops-owner'],
            })

    def test_endpoint_owed_surfaces_unreadable_tasks(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        t_ok = make_open_task('alpha-ok', 'worker-b', now - timedelta(hours=2))
        append_wait(t_ok, 'worker-b', 'worker-a', now - timedelta(hours=1))
        t_bad = {'id': 'alpha-bad', 'malformed': True, 'unreadable': True, 'error': 'Malformed issue row',
                 'status': 'unknown'}
        self.rows = [t_ok, t_bad]

        reply = endpoint.execute(self.root, {
            'project': self.project, 'actor': 'worker-a', 'action': 'owed', 'args': ['--json'],
        })
        self.assertEqual(0, reply['returncode'], reply)
        body = json.loads(reply['stdout'])
        self.assertEqual(['alpha-ok'], [item['task'] for item in body['items']])
        self.assertFalse(body['complete'])
        self.assertEqual(1, len(body['unavailable']))
        self.assertEqual('alpha', body['unavailable'][0]['project'])
        self.assertEqual('unreadable_tasks', body['unavailable'][0]['reason'])
        self.assertEqual(['alpha-bad'], [t['task'] for t in body['unavailable'][0]['tasks']])


@POSIX
class EndpointBackendMeOwedTests(ServerHarness):
    """PM decision (a), (b), and condition C3 on an EndpointBackend-backed HTTP service."""

    def setUp(self):
        self.tmp_path = Path(tempfile.mkdtemp(prefix='owed-ep-svc-'))
        self.addCleanup(shutil.rmtree, self.tmp_path, ignore_errors=True)
        self.ep_root = self.tmp_path / 'rt'
        (self.ep_root / 'bin').mkdir(parents=True)
        (self.ep_root / 'deployment.private.json').write_text(
            json.dumps({'password': 'x', 'operators': []}), encoding='utf-8')
        self.ep_rows = {}

        self.store = Store(self.tmp_path / 'state.json')
        self.admin_user = Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store)
        self.clock = [time.time()]
        self.service._now = lambda: self.clock[0]
        self.backend = http_service.EndpointBackend(sys.executable, str(ROOT / 'endpoint.py'),
                                                    str(self.ep_root), service=self.service)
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
                          ('vera', 'vera-password-1'), ('otto', 'otto-password-1')):
            uid = self.create_account(self.admin_tok, name, pwd)
            self.ids[name] = uid
            self.tokens[name] = self.login(name, pwd)[0]
        self.olive = self.tokens['olive']
        self.carl = self.tokens['carl']
        self.vera = self.tokens['vera']
        self.otto = self.tokens['otto']

        # Route EndpointBackend._ask's subprocess.run to endpoint.execute in-process with stub native rows.
        ep_rows = self.ep_rows
        ep_root = self.ep_root

        def fake_subprocess_run(argv, input=None, **kwargs):
            payload = json.loads(input)
            pid = payload.get('project')
            store_path = argv[argv.index('--authority-store') + 1]
            lock_path = argv[argv.index('--authority-lock') + 1]
            req_auth = '--require-authority' in argv
            cfg = http_authority.AuthorityConfig(store_path, lock_path)

            def fake_native_run(command, env=None, **opts):
                rest = list(command[command.index('--sandbox') + 1:])
                if rest[:1] == ['--actor']:
                    rest = rest[2:]
                if rest[:2] == ['export', '--all']:
                    rows = ep_rows.get(pid, [])
                    return _Completed('\n'.join(json.dumps(r) for r in rows) + ('\n' if rows else ''))
                return _Completed('[]\n')

            with mock.patch.object(endpoint.native, 'run', fake_native_run), \
                    mock.patch.object(endpoint.subprocess, 'run', fake_native_run):
                reply = endpoint.execute(ep_root, payload, authority_config=cfg, require_authority=req_auth)
            return _Completed(stdout=json.dumps(reply), returncode=0, stderr='')

        patcher = mock.patch.object(subprocess, 'run', fake_subprocess_run)
        patcher.start()
        self.addCleanup(patcher.stop)

        self._ensure_canonical_project('alpha', 'Alpha')
        self.assertEqual(200, self.request('PUT', '/v1/projects/alpha/members/' + self.ids['carl'],
                                           {'role': 'contributor'}, token=self.olive).status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/alpha/members/' + self.ids['vera'],
                                           {'role': 'viewer'}, token=self.olive).status)
        self.service.store.save()

    def _ensure_canonical_project(self, pid, name):
        (self.ep_root / 'projects' / pid / '.beads').mkdir(parents=True, exist_ok=True)
        (self.ep_root / 'projects' / pid / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.ep_rows.setdefault(pid, [])
        if pid not in self.service.state['projects']:
            made = self.request('POST', '/v1/projects', {'project_id': pid, 'name': name}, token=self.admin_tok)
            self.assertEqual(201, made.status, made.data)
            owner = self.request('PUT', '/v1/projects/%s/members/%s' % (pid, self.ids['olive']),
                                 {'role': 'owner'}, token=self.admin_tok)
            self.assertEqual(200, owner.status, owner.data)
            self.service.store.save()

    def owed(self, token, query=''):
        return self.request('GET', '/v1/me/owed' + query, token=token)

    def test_endpoint_backend_me_owed_lists_both_halves_oldest_first_and_enforces_Q1(self):
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc).replace(microsecond=0)
        # Task 1: named move to carl (not overdue, 3h ago).
        t_named = make_open_task('alpha-named', self.ids['carl'], now - timedelta(hours=4))
        append_request_changes(t_named, self.ids['carl'], self.ids['olive'], now - timedelta(hours=3),
                               next_actor_id=self.ids['carl'], due_at=iso(now + timedelta(hours=2)))
        # Task 2: open wait on carl (1h ago).
        t_wait = make_open_task('alpha-wait', self.ids['olive'], now - timedelta(hours=2))
        append_wait(t_wait, self.ids['olive'], self.ids['carl'], now - timedelta(hours=1),
                    expect_by=iso(now + timedelta(hours=3)))
        # Task 3: named move to carl, overridden by open lane state naming vera (Q1).
        t_over = make_open_task('alpha-over', self.ids['carl'], now - timedelta(hours=5))
        append_request_changes(t_over, self.ids['carl'], self.ids['olive'], now - timedelta(hours=4),
                               next_actor_id=self.ids['carl'])
        append_wait(t_over, self.ids['carl'], self.ids['vera'], now - timedelta(minutes=30))
        self.ep_rows['alpha'] = [t_named, t_wait, t_over]

        answer = self.owed(self.carl)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['alpha-named', 'alpha-wait'], [r['task'] for r in answer.data['items']])
        self.assertEqual(['named_move', 'wait'], [r['owed_by'] for r in answer.data['items']])
        self.assertFalse(answer.data['items'][0]['overdue'])
        self.assertFalse(answer.data['items'][1]['overdue'])
        self.assertTrue(answer.data['complete'])

    def test_endpoint_backend_T3_demotion_during_waiting_read_drops_project_on_in_lock_recheck(self):
        """Condition C3 (wait half on EndpointBackend): demotion between read and in-lock re-check drops rows."""
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc).replace(microsecond=0)
        self._ensure_canonical_project('beta', 'Beta')
        self.assertEqual(200, self.request('PUT', '/v1/projects/beta/members/' + self.ids['vera'],
                                           {'role': 'viewer'}, token=self.olive).status)
        self.service.store.save()
        t_a = make_open_task('alpha-w', self.ids['carl'], now - timedelta(hours=2))
        append_wait(t_a, self.ids['carl'], self.ids['vera'], now - timedelta(hours=1))
        t_b = make_open_task('beta-w', self.ids['carl'], now - timedelta(hours=2))
        append_wait(t_b, self.ids['carl'], self.ids['vera'], now - timedelta(hours=1))
        self.ep_rows['alpha'] = [t_a]
        self.ep_rows['beta'] = [t_b]

        # Sanity: both projects listed before demotion.
        before = self.owed(self.vera)
        self.assertEqual(200, before.status, before.data)
        self.assertEqual({'alpha-w', 'beta-w'}, {r['task'] for r in before.data['items']})

        real = self.backend.waiting_read

        def demoting(project_id, principal, args, actor, scope):
            res = real(project_id, principal, args, actor, scope)
            if project_id == 'beta':
                # Demote in memory after waiting_read returns (before in-lock re-check).
                self.service.state['memberships']['beta'].pop(self.ids['vera'], None)
            return res

        with mock.patch.object(self.backend, 'waiting_read', side_effect=demoting):
            after = self.owed(self.vera)
        self.assertEqual(200, after.status, after.data)
        self.assertEqual({'alpha-w'}, {r['task'] for r in after.data['items']})
        self.assertNotIn('beta', {e.get('project') for e in after.data.get('unavailable', [])})

    def test_endpoint_backend_T3_demotion_during_owed_snapshot_drops_project_on_in_lock_recheck(self):
        """Condition C3 (named-move half on EndpointBackend): demotion during owed_snapshot drops rows."""
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc).replace(microsecond=0)
        self._ensure_canonical_project('gamma', 'Gamma')
        self.assertEqual(200, self.request('PUT', '/v1/projects/gamma/members/' + self.ids['vera'],
                                           {'role': 'contributor'}, token=self.olive).status)
        self.service.store.save()
        t_g = make_open_task('gamma-m', self.ids['vera'], now - timedelta(hours=3))
        append_request_changes(t_g, self.ids['vera'], self.ids['olive'], now - timedelta(hours=2),
                               next_actor_id=self.ids['vera'])
        self.ep_rows['gamma'] = [t_g]

        before = self.owed(self.vera)
        self.assertEqual(200, before.status, before.data)
        self.assertIn('gamma-m', {r['task'] for r in before.data['items']})

        real = self.backend.owed_snapshot

        def demoting(project_id, when, principal, actor):
            found = real(project_id, when, principal, actor)
            if project_id == 'gamma':
                self.service.state['memberships']['gamma'].pop(self.ids['vera'], None)
            return found

        with mock.patch.object(self.backend, 'owed_snapshot', side_effect=demoting):
            after = self.owed(self.vera)
        self.assertEqual(200, after.status, after.data)
        self.assertNotIn('gamma-m', {r['task'] for r in after.data['items']})
        self.assertNotIn('gamma', {e.get('project') for e in after.data.get('unavailable', [])})

    def test_endpoint_backend_T4_unreadable_task_is_surfaced_in_unavailable(self):
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc).replace(microsecond=0)
        t_ok = make_open_task('alpha-ok', self.ids['carl'], now - timedelta(hours=2))
        append_wait(t_ok, self.ids['carl'], self.ids['vera'], now - timedelta(hours=1))
        t_bad = {'id': 'alpha-bad', 'malformed': True, 'unreadable': True, 'error': 'Malformed issue row',
                 'status': 'unknown'}
        self.ep_rows['alpha'] = [t_ok, t_bad]

        answer = self.owed(self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['alpha-ok'], [r['task'] for r in answer.data['items']])
        self.assertFalse(answer.data['complete'])
        entry = next((e for e in answer.data['unavailable']
                      if e.get('project') == 'alpha' and e.get('reason') == 'unreadable_tasks'), None)
        self.assertIsNotNone(entry, answer.data['unavailable'])
        self.assertEqual(['alpha-bad'], [t['task'] for t in entry.get('tasks', [])])

    def test_endpoint_backend_owed_snapshot_enforces_live_authority_in_endpoint(self):
        self._ensure_canonical_project('delta', 'Delta')
        self.service.store.save()
        principal = self.service.authenticate(self.vera)
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc)
        # Vera is not a member of delta -> endpoint refuses owed_snapshot with 403.
        with self.assertRaises(http_service.HttpError) as caught:
            self.backend.owed_snapshot('delta', now, principal, principal.actor or principal.user_id)
        self.assertEqual(403, caught.exception.status)


if __name__ == '__main__':
    unittest.main()
