"""kittrial-5bb.596 r3: the Agents page's cold load, lock stall and route counts.

F3 (this section): save_soon is a try-lock. The state lock is held by ANOTHER PROCESS; a refusal audit made
through save_soon returns at once (a fake clock proves it used no wait), stays in memory, and both audits
reach disk after the lock is released and the next ordinary save runs.
"""
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import agent_page_direct as direct  # noqa: E402
import http_auth  # noqa: E402
import http_authority  # noqa: E402
import http_service  # noqa: E402
import test_bd_label_aliases as realbd  # noqa: E402
import test_http_review_fixes as fixes  # noqa: E402

#: A separate interpreter that takes <state>.lock and holds it until its stdin closes.
LOCKER = """
import sys
import http_authority
with http_authority.file_lock(sys.argv[1]):
    print('held', flush=True)
    sys.stdin.readline()
"""


class FakeClock:
    """A deterministic clock for http_authority.file_lock: sleep advances it instead of waiting."""
    def __init__(self, real):
        self.real = real
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds

    def __getattr__(self, name):
        return getattr(self.real, name)


def hold_state_lock_in_child(test, path):
    child = subprocess.Popen([sys.executable, '-c', LOCKER, str(path)], cwd=str(KIT),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
    def cleanup():
        try:
            if child.stdin:
                child.stdin.close()
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
        finally:
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
    test.addCleanup(cleanup)
    line = child.stdout.readline().strip()
    if line != 'held':
        test.fail('the lock-holding child did not start: %r; stderr: %r'
                  % (line, child.stderr.read() if child.poll() is not None else '<still running>'))
    return child


def release_child_lock(test, child):
    child.stdin.close()
    child.stdin = None
    code = child.wait(timeout=30)
    test.assertEqual(0, code, child.stderr.read() if code else '')


class SaveSoonTests(fixes.Harness):
    def disk(self):
        return json.loads(self.store.path.read_text(encoding='utf-8'))

    def fake_lock_waits(self):
        """Capture the timeouts save_soon passes to file_lock, using a fake clock instead of wall time."""
        clock = FakeClock(http_authority.time)
        waits = []
        real = http_auth.file_lock

        def file_lock(path, timeout=60.0, poll=0.02, shared=False):
            if str(path) == str(self.store.path) + '.lock':
                waits.append(timeout)
            return real(path, timeout=timeout, poll=poll, shared=shared)
        return clock, waits, patch.object(http_authority, 'time', clock), patch.object(http_auth, 'file_lock', file_lock)

    def test_state_lock_does_not_stall_boot(self):
        token = self.login(fixes.ADMIN, fixes.ADMIN_PASSWORD)[0]
        child = hold_state_lock_in_child(self, str(self.store.path) + '.lock')
        clock, waits, time_patch, lock_patch = self.fake_lock_waits()
        with time_patch, lock_patch:
            result = self.store.save_soon('the audit entry of a refusal')
        self.assertIs(False, result)
        self.assertTrue(waits, 'save_soon never tried the state lock')
        # C4: a COUNT/fake-clock gate, not a wall-clock assertion. A restored SOON_WAIT=5.0 fails here by
        # assertion (the timeout and the fake elapsed clock are both 0 for a try-lock).
        self.assertTrue(all(0.0 <= wait <= 0.1 for wait in waits), waits)
        self.assertEqual(0.0, clock.now, 'save_soon spent %r fake seconds waiting for the lock' % clock.now)
        self.assertEqual(0, clock.sleeps, 'file_lock slept while save_soon held Store.lock')
        answer = self.request('GET', '/v1/sessions/current', token=token)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIsNotNone(self.store.unsaved_since)
        release_child_lock(self, child)

    def test_a_refusal_audit_stays_in_memory_and_both_audits_reach_disk_after_release(self):
        before_state = len(self.store.state['audit'])
        before_disk = len(self.disk()['audit'])
        child = hold_state_lock_in_child(self, str(self.store.path) + '.lock')
        clock, waits, time_patch, lock_patch = self.fake_lock_waits()
        with time_patch, lock_patch:
            self.service.audit('req-596-1', None, 'authorization', 'denied', reason='unauthenticated')
            first = self.store.save_soon('the audit entry of a refusal')
            self.assertEqual([0.0], [wait for wait in waits if wait <= 0.1] or waits,
                             'the first try did not use SOON_WAIT')
            self.assertIs(False, first)
            self.assertEqual(0.0, clock.now)
            self.assertIsNotNone(self.store.unsaved_since)
            self.assertEqual(before_state + 1, len(self.store.state['audit']))
            self.assertEqual(before_disk, len(self.disk()['audit']))
            # A second refusal while the lock is still held loses nothing: both audits stay in memory.
            self.service.audit('req-596-2', None, 'authorization', 'denied', reason='unauthenticated')
            second = self.store.save_soon('the audit entry of a refusal')
            self.assertIs(False, second)
            self.assertEqual(0.0, clock.now)
            self.assertEqual(before_state + 2, len(self.store.state['audit']))
            self.assertEqual(before_disk, len(self.disk()['audit']))
        self.assertEqual(0, clock.sleeps, 'file_lock slept while save_soon held Store.lock')
        self.assertTrue(all(wait <= 0.1 for wait in waits), waits)
        release_child_lock(self, child)
        # The next ordinary save writes both refusal audits.
        self.store.save()
        self.assertIsNone(self.store.unsaved_since)
        on_disk = self.disk()['audit']
        self.assertEqual(before_state + 2, len(on_disk))
        reasons = [(event['request_id'], event['action'], event['outcome'], event['reason'])
                   for event in on_disk[-2:]]
        self.assertEqual([('req-596-1', 'authorization', 'denied', 'unauthenticated'),
                          ('req-596-2', 'authorization', 'denied', 'unauthenticated')], reasons)

    def test_soon_wait_knob_sets_the_first_lock_wait(self):
        # r4 S3(2): save_soon must keep reading Store.SOON_WAIT; a hard-coded wait=0.0 fails here.
        child = hold_state_lock_in_child(self, str(self.store.path) + '.lock')
        clock, waits, time_patch, lock_patch = self.fake_lock_waits()
        with patch.object(self.store, 'SOON_WAIT', 0.25), time_patch, lock_patch:
            result = self.store.save_soon('the audit entry of a refusal')
        self.assertIs(False, result)
        self.assertTrue(waits, 'save_soon never tried the state lock')
        self.assertEqual(0.25, waits[0])
        release_child_lock(self, child)

    def test_stop_activity_flushes_an_unsaved_refusal_audit(self):
        # r4 N1: a refusal audit left in memory by save_soon (the lock was held by another process)
        # must reach disk in the bounded stop_activity flush, with no activity stamp pending.
        before_disk = self.disk()['audit']
        self.assertNotIn('req-596-stop', [event.get('request_id') for event in before_disk])
        child = hold_state_lock_in_child(self, str(self.store.path) + '.lock')
        self.service.audit('req-596-stop', None, 'authorization', 'denied', reason='unauthenticated')
        saved = self.store.save_soon('the audit entry of a refusal')
        self.assertIs(False, saved)
        self.assertIsNotNone(self.store.unsaved_since)
        self.assertEqual(before_disk, self.disk()['audit'])
        release_child_lock(self, child)
        self.service.stop_activity()
        on_disk = self.disk()['audit']
        found = [event for event in on_disk if event.get('request_id') == 'req-596-stop']
        self.assertEqual(1, len(found), on_disk)
        self.assertEqual(('authorization', 'denied', 'unauthenticated'),
                         (found[0]['action'], found[0]['outcome'], found[0]['reason']))



class ProjectRouteCoverageTests(fixes.EndpointCase):
    """kittrial-5bb.596 r3 F1: the project Agents route reads its one project once for every card.

    Plan tests 1-3, with plan test 2 (originally a wall-clock bound) made a COUNT gate per condition C4.
    Rows = 5,000 open unassigned tasks, agents = 40, as at the JJBP shape; the backend's work answer is
    stubbed and counted so the route's own read counts, not CI timing, are the gate.
    """
    AGENTS = 40
    ROWS = 5000

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.project = self.create_project(self.admin, 'Alpha')
        for index in range(self.AGENTS):
            made = self.request('POST', '/v1/agents',
                                {'name': 'agent-%02d' % index, 'projects': [self.project],
                                 'claim_limit': 50}, token=self.admin)
            self.assertEqual(201, made.status, made.data)

    def stubbed_work(self, rows=None, claimable=True):
        rows = self.ROWS if rows is None else rows
        real = self.backend._run
        calls = Counter()

        def run(action, project, reader, args, *rest, **kwargs):
            if action != 'work':
                return real(action, project, reader, args, *rest, **kwargs)
            calls[project] += 1
            items = [{'task': '%s-%05d' % (project, index), 'title': 'task %d' % index,
                      'status': 'open', 'priority': 2, 'issue_type': 'task',
                      'review_state': 'none', 'claimable': claimable, 'owner': None,
                      'open_items': 0} for index in range(rows)]
            return {'items': items, 'total': rows,
                    'next_offset': 0 + rows if rows > 1000 else None}
        return calls, patch.object(self.backend, '_run', side_effect=run)

    def test_project_agents_one_read_and_one_claiming_read(self):
        calls, work = self.stubbed_work()
        actionable = []
        real_actionable = http_service.ApiHandler._project_agent_has_actionable

        def capture(handler, principal, project_id, item, **kwargs):
            value = real_actionable(handler, principal, project_id, item, **kwargs)
            actionable.append(value)
            return value
        with work, patch.object(self.backend, 'claiming_state',
                                wraps=self.backend.claiming_state) as claiming, \
                patch.object(http_service.ApiHandler, '_project_agent_has_actionable',
                             autospec=True, side_effect=capture):
            answer = self.request('GET', '/v1/projects/%s/agents' % self.project, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(self.AGENTS, answer.data['total'])
        self.assertEqual({self.project: 1}, dict(calls))
        self.assertLessEqual(claiming.call_count, 1, claiming.call_count)
        self.assertEqual([True] * self.AGENTS, actionable)

    def test_project_agents_authority_and_row_index_are_per_request(self):
        # Plan test 2's gate, as counts per C4: the project read is authorized once and rechecked once,
        # not once per agent; the route never falls back to the per-agent owned-row scan.
        calls, work = self.stubbed_work()
        owned = http_service.ApiHandler._agent_owned_rows
        owned_calls = []

        def count_owned(read, actor):
            owned_calls.append(actor)
            return owned(read, actor)
        real_may_read = http_service.ApiHandler._agent_may_read
        authority_calls = []

        def count_may_read(handler, principal, project_id, moment=None):
            authority_calls.append(project_id)
            return real_may_read(handler, principal, project_id, moment=moment)
        with work, \
                patch.object(http_service.ApiHandler, '_agent_owned_rows', side_effect=count_owned), \
                patch.object(http_service.ApiHandler, '_agent_may_read', autospec=True,
                             side_effect=count_may_read):
            answer = self.request('GET', '/v1/projects/%s/agents' % self.project, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(self.AGENTS, answer.data['total'])
        self.assertLessEqual(len(authority_calls), 2, authority_calls)
        self.assertEqual([], owned_calls)
        self.assertEqual({self.project: 1}, dict(calls))

    def test_project_agents_server_timing(self):
        calls, work = self.stubbed_work(rows=10)
        with work:
            answer = self.request('GET', '/v1/projects/%s/agents' % self.project, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        timing = answer.headers.get('server-timing') or ''
        for phase in ('claiming;dur=', 'work;dur=', 'own;dur='):
            self.assertIn(phase, timing, timing)

    def test_project_agents_demotion_during_read_is_403_without_server_timing(self):
        # r4 S3(1): the project route's final check_authority(only_project) fires when the caller
        # loses CAP_PROJECT_ADMIN during its one project read: 403 and no Server-Timing header.
        admin_id = self.admin_user['id']
        real_run = self.backend._run
        demoted = []

        def run(action, project, reader, args, *rest, **kwargs):
            if action == 'work' and not demoted:
                with self.service.store.lock:
                    self.service.state['users'][admin_id]['superuser'] = False
                    self.service.state['memberships'][self.project][admin_id] = 'contributor'
                    self.service.store.save()
                demoted.append(project)
            return real_run(action, project, reader, args, *rest, **kwargs)
        with patch.object(self.backend, '_run', side_effect=run):
            answer = self.request('GET', '/v1/projects/%s/agents' % self.project, token=self.admin)
        self.assertEqual([self.project], demoted)
        self.assertEqual(403, answer.status, answer.data)
        self.assertIsNone(answer.headers.get('server-timing'), answer.headers)


@unittest.skipIf(realbd.BD is None or realbd.endpoint is None or not sys.platform.startswith('linux'),
                 'requires a real bd binary and the POSIX endpoint on Linux')
class ColdPageDirectTests(unittest.TestCase):
    """kittrial-5bb.596 r3 F2 / r4 M1 / r5 option A on a real bd/dolt deployment: P=10 projects, absent-index cold.

    One project (pp) has 1,200 open rows, past the page bound's 1,000 rows: the page reports complete:false,
    takes the work path for pp (one or more work processes) and writes NO index for pp, while the other nine
    under-bound projects stay direct in the same batch and build their indexes. The complete:true one-batch
    claim is on the nine under-bound projects (paged as their owner), and Cold1 owns the last 200 pp rows by
    id (past the bound in the queue's task-id order): its card is unknown/truncated, never idle.
    """
    PROJECTS = 10
    OVER_BOUND_ROWS = 1200
    SMALL_ROWS = 20
    AGENTS = 2

    @classmethod
    def setUpClass(cls):
        cls.fixture = type('ColdFixture', (realbd.RealBdLabelAliasTests,), {})
        cls.fixture.setUpClass()
        cls.root = cls.fixture.root
        cls.port = cls.fixture.port
        cls._server = None
        try:
            cls.pids = ['pp'] + ['cold%02d' % i for i in range(1, cls.PROJECTS)]
            cls.under_pids = cls.pids[1:]
            for pid in cls.pids[1:]:
                proj = cls.root / 'projects' / pid
                proj.mkdir(parents=True)
                init = [str(cls.root / 'bin' / 'bd'), 'init', '--server', '--external', '--server-host', '127.0.0.1',
                        '--server-port', str(cls.port), '--server-user', 'root', '--prefix', pid,
                        '--database', pid, '--skip-agents', '--skip-hooks', '--non-interactive']
                done = subprocess.run(init, cwd=str(proj), env=realbd.admin.environment(cls.root),
                                      capture_output=True, text=True, timeout=300)
                if done.returncode:
                    raise AssertionError('bd init %s failed: %s %s' % (pid, done.stdout[-300:], done.stderr[-300:]))
            for pid in cls.pids:
                proj = cls.root / 'projects' / pid
                count = cls.OVER_BOUND_ROWS if pid == 'pp' else cls.SMALL_ROWS
                rows = ''.join(json.dumps({'title': 'task %d' % index, 'status': 'open', 'priority': 2,
                                           'issue_type': 'task', 'assignee': None,
                                           'created_at': '2026-11-01T00:00:00Z'}) + '\n'
                               for index in range(count))
                done = subprocess.run([str(cls.root / 'bin' / 'bd'), 'import', '-'], cwd=str(proj),
                                      env=realbd.admin.environment(cls.root), input=rows,
                                      capture_output=True, text=True, timeout=600)
                if done.returncode:
                    raise AssertionError('bd import %s failed: %s %s' % (pid, done.stdout[-300:], done.stderr[-300:]))
            for pid in cls.pids:
                sql = "USE `%s`; CALL DOLT_COMMIT('-Am', 'import');" % pid
                done = subprocess.run([str(cls.root / 'bin' / 'dolt'), '--host', '127.0.0.1', '--port', str(cls.port),
                                       '--no-tls', '--user', 'root', 'sql', '--result-format', 'json'],
                                      input=sql, env=realbd.admin.environment(cls.root), cwd=str(cls.root),
                                      capture_output=True, text=True, timeout=300)
                if done.returncode:
                    raise AssertionError('dolt commit %s failed: %s' % (pid, done.stderr[-300:]))
            store = http_auth.Store(cls.root / 'state.json')
            user = http_auth.Service.bootstrap_superuser(store, 'root-admin', 'root-admin-password')
            cls.service = http_auth.Service(store)
            under_id = 'usr_under_admin'
            with store.lock:
                state = cls.service.state
                under = {'id': under_id, 'username': 'under-admin', 'display_name': 'under-admin',
                         'password': http_auth.hash_password('under-admin-password'),
                         'superuser': False, 'disabled': False, 'created_at': '2026-12-14T00:00:00Z'}
                state['users'][under_id] = under
                state['usernames']['under-admin'] = under_id
                for pid in cls.pids:
                    state['projects'][pid] = {'id': pid, 'name': pid, 'created_by': user['id'],
                                              'created_at': '2026-12-14T00:00:00Z', 'archived': False}
                    state['memberships'][pid] = {user['id']: 'owner'}
                    if pid in cls.under_pids:
                        state['memberships'][pid][under_id] = 'owner'
                store.save()
            cls.backend = http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(cls.root),
                                                       service=cls.service)
            cls.httpd = http_service.create_server(cls.service, cls.backend, host='127.0.0.1', port=0,
                                                   trusted_proxies=(), max_body=http_service.MAX_BODY_BYTES)
            cls.server_port = cls.httpd.server_address[1]
            cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
            cls.thread.start()
            cls._server = True
            status, _headers, data = cls.request('POST', '/v1/sessions',
                                                 {'username': 'root-admin', 'password': 'root-admin-password'})
            if status != 201:
                raise AssertionError('login failed: %s %s' % (status, data))
            cls.token = data['session']['token']
            cls.cold_agent_ids = []
            for index in range(cls.AGENTS):
                status, _headers, made = cls.request('POST', '/v1/agents',
                                                     {'name': 'Cold%d' % index, 'working_directory': '/x',
                                                      'projects': cls.pids, 'claim_limit': 50}, token=cls.token)
                if status != 201:
                    raise AssertionError('agent create failed: %s %s' % (status, made))
                cls.cold_agent_ids.append(made['agent']['id'])
            # The under-bound owner and its one agent: a page scoped to the nine projects under the bound.
            status, _headers, made = cls.request('POST', '/v1/agents',
                                                 {'name': 'Under0', 'working_directory': '/x',
                                                  'owner': under_id, 'projects': cls.under_pids,
                                                  'claim_limit': 50}, token=cls.token)
            if status != 201:
                raise AssertionError('under agent create failed: %s %s' % (status, made))
            status, _headers, data = cls.request('POST', '/v1/sessions',
                                                 {'username': 'under-admin', 'password': 'under-admin-password'})
            if status != 201:
                raise AssertionError('under login failed: %s %s' % (status, data))
            cls.under_token = data['session']['token']
            # Cold1 owns the last 200 pp rows by id: past the 1,000-row bound in the queue's task-id order.
            sql = ("USE `pp`; UPDATE issues SET assignee = '%s' ORDER BY id DESC LIMIT 200; "
                   "CALL DOLT_COMMIT('-Am', 'assign last 200 pp rows to Cold1');" % cls.cold_agent_ids[1])
            done = subprocess.run([str(cls.root / 'bin' / 'dolt'), '--host', '127.0.0.1', '--port', str(cls.port),
                                   '--no-tls', '--user', 'root', 'sql', '--result-format', 'json'],
                                  input=sql, env=realbd.admin.environment(cls.root), cwd=str(cls.root),
                                  capture_output=True, text=True, timeout=300)
            if done.returncode:
                raise AssertionError('assign pp rows failed: %s' % done.stderr[-300:])
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, '_server', None):
            cls.httpd.shutdown()
            cls.httpd.server_close()
            cls.thread.join(timeout=5)
            cls._server = None
        fixture = getattr(cls, 'fixture', None)
        if fixture is not None:
            realbd.stop_server_for(fixture)
            realbd.remove_scratch(fixture._tmp)
            cls.fixture = None

    @classmethod
    def request(cls, method, path, body=None, token=None, timeout=180):
        client = http.client.HTTPConnection('127.0.0.1', cls.server_port, timeout=timeout)
        headers = {'Content-Type': 'application/json'} if body is not None else {}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        try:
            client.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = client.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), json.loads(raw) if raw else None
        finally:
            client.close()

    def setUp(self):
        for pid in self.pids:
            (self.root / 'projects' / pid / direct.INDEX_NAME).unlink(missing_ok=True)

    def measure(self, path, token=None):
        calls = []
        batches = []
        real_run = self.backend._run
        real_batch = direct.run_batch

        def run(action, project, actor, args, *rest, **kwargs):
            calls.append((action, project))
            return real_run(action, project, actor, args, *rest, **kwargs)

        def batch(root, sql, timeout=direct.READ_TIMEOUT_SECONDS):
            batches.append(sql)
            return real_batch(root, sql, timeout=timeout)
        with patch.object(self.backend, '_run', side_effect=run), \
                patch.object(direct, 'run_batch', side_effect=batch):
            status, headers, data = self.request('GET', path, token=token or self.token)
        work = [call for call in calls if call[0] == 'work']
        return status, headers, data, work, batches

    def test_cold_page_over_bound_keeps_work_path_banner_and_no_partial_index(self):
        # r5 M1 option A: pp has 1,200 open rows (past the 1,000 bound): complete:false, pp takes the
        # work path (>=1 work process) and gets no index, while the nine under-bound projects stay
        # direct in the SAME one batch. Cold1's own last 200 pp rows pass the bound: its card is
        # truncated/unknown, never idle (GLM lost-agent case).
        status, headers, data, work, batches = self.measure('/v1/agents?limit=100')
        self.assertEqual(200, status, data)
        self.assertIs(False, data['complete'], data.get('complete'))
        self.assertEqual(3, len(data['items']))
        self.assertTrue([c for c in work if c[1] == 'pp'], work)
        self.assertEqual([], [c for c in work if c[1] != 'pp'], work)
        self.assertEqual(1, len(batches), len(batches))
        self.assertIsNone(direct.read_index(self.root / 'projects' / 'pp'))
        self.assertFalse((self.root / 'projects' / 'pp' / direct.INDEX_NAME).exists(),
                         'a truncated read must not write an index for pp')
        for pid in self.under_pids:
            self.assertIsNotNone(direct.read_index(self.root / 'projects' / pid), pid)
        cards = {item['id']: item for item in data['items']}
        lost = cards[self.cold_agent_ids[1]]['attention']
        self.assertNotEqual('idle', lost['state'], lost)
        self.assertIs(True, lost['snapshot_truncated'], lost)
        self.assertIs(True, lost['own_tasks_truncated'], lost)
        self.assertIn('work;dur=', headers.get('Server-Timing') or headers.get('server-timing') or '')

    def test_cold_page_under_bound_one_direct_batch_complete_true(self):
        # The complete:true one-batch claim: the nine under-bound projects on their owner's page.
        status, headers, data, work, batches = self.measure('/v1/agents?limit=100', token=self.under_token)
        self.assertEqual(200, status, data)
        self.assertIs(True, data['complete'], data.get('complete'))
        self.assertEqual(1, len(data['items']))
        self.assertEqual([], work)
        self.assertEqual(1, len(batches), len(batches))
        for pid in self.under_pids:
            self.assertIsNotNone(direct.read_index(self.root / 'projects' / pid), pid)

    def test_project_route_cold_uses_one_direct_batch_and_no_work(self):
        target = self.under_pids[0]
        status, headers, data, work, batches = self.measure('/v1/projects/%s/agents' % target,
                                                            token=self.under_token)
        self.assertEqual(200, status, data)
        self.assertEqual(3, data['total'])
        self.assertEqual([], work)
        self.assertEqual(1, len(batches), len(batches))
        self.assertIsNotNone(direct.read_index(self.root / 'projects' / target))
        timing = headers.get('Server-Timing') or headers.get('server-timing') or ''
        for phase in ('claiming;dur=', 'work;dur=', 'own;dur='):
            self.assertIn(phase, timing, timing)

    def test_warm_page_one_direct_batch_and_no_work(self):
        self.measure('/v1/agents?limit=100', token=self.under_token)
        status, headers, data, work, batches = self.measure('/v1/agents?limit=100', token=self.under_token)
        self.assertEqual(200, status, data)
        self.assertIs(True, data['complete'], data.get('complete'))
        self.assertEqual([], work)
        self.assertEqual(1, len(batches), len(batches))
        for pid in self.under_pids:
            self.assertIsNotNone(direct.read_index(self.root / 'projects' / pid), pid)

    def test_absent_index_reads_direct_but_damaged_index_falls_back_visibly(self):
        # Absent index on a clean project: direct read, one batch, no work (this is the cold state).
        status, headers, data, work, batches = self.measure('/v1/agents?limit=100', token=self.under_token)
        self.assertEqual(200, status, data)
        self.assertIs(True, data['complete'], data.get('complete'))
        self.assertEqual([], work)
        self.assertEqual(1, len(batches))
        # Delete one index -> absent again: still direct, complete true, no work.
        victim = self.under_pids[-1]
        victim_path = self.root / 'projects' / victim / direct.INDEX_NAME
        victim_path.unlink()
        status, headers, data, work, batches = self.measure('/v1/agents?limit=100', token=self.under_token)
        self.assertEqual(200, status, data)
        self.assertIs(True, data['complete'], data.get('complete'))
        self.assertEqual([], work)
        self.assertEqual(1, len(batches))
        self.assertIsNotNone(direct.read_index(self.root / 'projects' / victim))
        # A DAMAGED index is not absent: visible work-path fallback (complete false, work process), as .592.
        victim_path.write_text('{damaged', encoding='utf-8')
        status, headers, data, work, batches = self.measure('/v1/agents?limit=100', token=self.under_token)
        self.assertEqual(200, status, data)
        self.assertIs(False, data['complete'], data.get('complete'))
        self.assertTrue(work, work)
        self.assertEqual(1, len(batches), len(batches))

    def test_over_bound_reads_incompletely_and_writes_no_partial_index(self):
        # r4 M1 / r5 option A: a project past the page bound is read truthfully as incomplete and its
        # index is NOT written from the truncated page (a complete:true truncation would poison closed_open).
        pp_path = self.root / 'projects' / 'pp' / direct.INDEX_NAME
        self.assertIsNone(direct.read_index(self.root / 'projects' / 'pp'))
        got = self.backend.agent_page_direct(['pp'])
        snapshot = got.get('pp')
        self.assertIsNotNone(snapshot)
        self.assertIs(False, snapshot.get('complete'), snapshot.get('complete'))
        self.assertIsNone(direct.read_index(self.root / 'projects' / 'pp'))
        self.assertFalse(pp_path.exists(), 'a truncated read must not write an index')


if __name__ == '__main__':
    unittest.main()
