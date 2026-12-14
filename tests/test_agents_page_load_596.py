"""kittrial-5bb.596 r3: the Agents page's cold load, lock stall and route counts.

F3 (this section): save_soon is a try-lock. The state lock is held by ANOTHER PROCESS; a refusal audit made
through save_soon returns at once (a fake clock proves it used no wait), stays in memory, and both audits
reach disk after the lock is released and the next ordinary save runs.
"""
import json
import os
import subprocess
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import http_auth  # noqa: E402
import http_authority  # noqa: E402
import http_service  # noqa: E402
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


if __name__ == '__main__':
    unittest.main()
