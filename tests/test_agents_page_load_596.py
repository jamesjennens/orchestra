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
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import http_auth  # noqa: E402
import http_authority  # noqa: E402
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


if __name__ == '__main__':
    unittest.main()
