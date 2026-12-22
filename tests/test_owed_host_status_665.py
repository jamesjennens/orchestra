"""The host owed projection shows only its own delivery status."""
import json
import unittest
from datetime import datetime, timedelta, timezone
import work
from test_owed_r2_664 import append_wait, make_open_task


class HostOwedStatus(unittest.TestCase):
    def test_host_view_shows_own_undelivered_and_verified_inactive(self):
        now = datetime.now(timezone.utc)
        row = make_open_task('alpha-1', 'worker-b', now - timedelta(hours=2))
        append_wait(row, 'worker-b', 'worker-a', now - timedelta(hours=1))
        key = json.dumps(['alpha', 'worker-a', 'alpha-1'], separators=(',', ':'))
        state = {'wake_undelivered': {key: 'no-live-carrier'}, 'wake_requests': {
            'wake-1': {'id': 'wake-1', 'project': 'alpha', 'recipient': 'worker-a', 'task': 'alpha-1',
                       'state': 'inactive', 'result': 'inactive', 'finished_at': 20}}}
        result = work.owed([row], 'worker-a', {}, ['--json'], operators=['ops-owner'], project='alpha',
                           now=now, authority_state=state)
        [item] = result['items']
        self.assertEqual('no-live-carrier', item.get('undelivered'))
        self.assertIs(True, item.get('inactive'))

    def test_owed_status_import_does_not_require_posix_fcntl(self):
        import subprocess
        import sys
        source = '''import builtins
real = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == "fcntl":
        raise ImportError("unavailable on this platform")
    return real(name, *args, **kwargs)
builtins.__import__ = guarded
import overdue_inbox
assert overdue_inbox.undelivered({}, "p", "a", "t") is None
'''
        run = subprocess.run([sys.executable, '-c', source], capture_output=True, text=True)
        self.assertEqual(0, run.returncode, run.stderr)

    def test_unrecognized_mark_never_claims_inactive(self):
        try:
            import overdue_inbox
        except ImportError:
            self.fail("overdue inbox implementation is missing")
        key = json.dumps(['alpha', 'worker-a', 'alpha-1'], separators=(',', ':'))
        self.assertIsNone(overdue_inbox.undelivered({key: 'inactive'}, 'alpha', 'worker-a', 'alpha-1'))
