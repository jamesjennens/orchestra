"""The one limit of the direct read of one task (kittrial-tu4j): 8 seconds.

It holds for the task page's read (task_direct.read) and for the direct history read. A client that answers in
3 seconds is used; one that never answers is stopped at the limit, leaves no process behind, and the page comes
by the slow way (the export). The fake client is a Python program standing in for dolt; no server is involved.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import agent_page_direct as direct  # noqa: E402
import briefing  # noqa: E402
from test_history_direct import answer  # noqa: E402

LIMIT = 8
#: How much later than the limit a stopped read may end: the room for ending the client and for decoding.
LATE = 1.5

#: The task page's client: one canned answer per boundary, after a pause, then the closing pair at the end.
TASK_CLIENT = r'''
import os, sys, time
pause, pidfile, *phases = sys.argv[1:-2]
open(pidfile, 'w').write(str(os.getpid()))
phases = [bytes.fromhex(p) for p in phases]
time.sleep(float(pause))
out = sys.stdout.buffer
for line in sys.stdin.buffer:
    if b"AS boundary;" in line:
        marker = line.split(b"'")[1]
        out.write(phases.pop(0) + b'boundary\n' + marker + b'\n')
        out.flush()
    elif b"AS finished;" in line:
        out.write(b'finished\ncomplete\n')
        out.flush()
'''

#: The history read's client: the whole query on stdin, then the answer after a pause.
HISTORY_CLIENT = r'''
import os, sys, time
pause, pidfile, answer = sys.argv[1:-2]
open(pidfile, 'w').write(str(os.getpid()))
sys.stdin.buffer.read()
time.sleep(float(pause))
sys.stdout.buffer.write(bytes.fromhex(answer))
'''


@unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
class OneLimit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'deployment.private.json').write_text(json.dumps(dict(port='9876', password='synthetic')))
        self.pidfile = self.root / 'client.pid'
        for name, value in (('project_database', 'pp'), ('database_owners', {'pp': ['pp']})):
            patcher = patch.object(direct, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self, program, pause, *phases):
        argv = [sys.executable, '-I', '-c', program, str(pause), str(self.pidfile), *phases,
                '--result-format', 'json']
        return patch.object(direct, 'dolt_argv', return_value=argv)

    def task_client(self, pause):
        phases = (answer(), b'related\ncomment_id,issue_id,author,created_at,size,text\n', b'correction\nflag\n')
        return self.client(TASK_CLIENT, pause, *(p.hex() for p in phases))

    def history_client(self, pause):
        return self.client(HISTORY_CLIENT, pause, answer().hex())

    def assert_gone(self):
        pid = int(self.pidfile.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)                 # reaped, not a zombie: a zombie still answers signal 0

    def timed(self, call):
        start = time.monotonic()
        result = call()
        return result, time.monotonic() - start

    def test_the_limit_stands_in_one_place(self):
        self.assertEqual(LIMIT, briefing.DIRECT_TASK_READ_SECONDS)
        # The room left for ending the client and for decoding: client, read, alarm.
        self.assertLess(briefing._HISTORY_CLIENT_SECONDS, briefing._HISTORY_READ_SECONDS)
        self.assertEqual(briefing.DIRECT_TASK_READ_SECONDS, briefing._HISTORY_READ_SECONDS)
        self.assertAlmostEqual(0.20, briefing._HISTORY_READ_SECONDS - briefing._HISTORY_CLIENT_SECONDS)

    def test_a_task_read_of_three_seconds_is_used(self):
        with self.task_client(3):
            rows, took = self.timed(lambda: briefing._direct_task_rows(self.root, 'pp', 'pp-a'))
        self.assertIsNotNone(rows)
        self.assertEqual('pp-a', rows[0]['id'])
        self.assertGreaterEqual(took, 3)
        self.assert_gone()

    def test_a_task_read_that_never_ends_stops_at_the_limit_and_the_page_comes_by_the_export(self):
        import test_briefing
        run = Mock(spec=[], return_value=''.join(json.dumps(r) + '\n' for r in test_briefing.rows()))
        with self.task_client(1000), patch.object(direct, 'database_owners', return_value={'pp': [test_briefing.PROJECT]}):
            page, took = self.timed(lambda: briefing.execute(self.root, self.root, test_briefing.PROJECT, 'reader',
                                                             'brief', [test_briefing.TASK, '--json'], {}, run))
        self.assertGreaterEqual(took, LIMIT)
        self.assertLess(took, LIMIT + LATE)
        self.assertEqual(test_briefing.TASK, json.loads(page)['task'])
        run.assert_any_call(['export', '--all'])
        self.assert_gone()

    def test_the_task_read_alarm_follows_the_read(self):
        import task_direct
        armed = []
        real = task_direct.signal.setitimer

        def record(which, seconds, *rest):
            armed.append(seconds)
            return real(which, seconds, *rest)
        with patch.object(task_direct, '_read', return_value=None) as read, \
                patch.object(task_direct.signal, 'setitimer', side_effect=record):
            task_direct.read(self.root, 'pp', 'pp-a')
        deadline = read.call_args.args[4] - time.monotonic()
        self.assertGreater(armed[0], briefing.DIRECT_TASK_READ_SECONDS)
        self.assertLess(armed[0], briefing.DIRECT_TASK_READ_SECONDS + 0.1)
        self.assertLess(deadline, armed[0])
        self.assertGreater(deadline, briefing.DIRECT_TASK_READ_SECONDS - 1)

    def test_a_history_read_of_three_seconds_is_used(self):
        with self.history_client(3):
            rows, took = self.timed(lambda: briefing._direct_history_rows(self.root, 'pp', 'pp-a'))
        self.assertIsNotNone(rows)
        self.assertEqual('pp-a', rows[0]['id'])
        self.assertGreaterEqual(took, 3)
        self.assert_gone()

    def test_a_history_read_that_never_ends_stops_at_the_limit_and_the_page_comes_by_the_export(self):
        run = Mock(spec=[], return_value='{"id":"pp-a","title":"exported"}\n')
        with self.history_client(1000):
            page, took = self.timed(lambda: briefing.execute(self.root, self.root, 'pp', 'reader', 'history',
                                                             ['pp-a', '--json'], {}, run))
        self.assertGreaterEqual(took, briefing._HISTORY_CLIENT_SECONDS)
        self.assertLess(took, LIMIT + LATE)
        self.assertEqual(0, json.loads(page)['total_entries'])
        run.assert_called_once_with(['export', '--all'])
        self.assert_gone()


if __name__ == '__main__':
    unittest.main()
