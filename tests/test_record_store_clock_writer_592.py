"""kittrial-5bb.592 r3 (clock-writer): concurrent authenticated requests in one process take turns at the
record store's clock write, instead of polling SQLite's busy handler until its timeout.

Measured before this fix (t592/measure/stamps.py, 8 threads x 25 GET /v1/agents): 2 of 200 reads answered 500
after 30.04 s, every thread inside RecordStore.monotonic_now's BEGIN IMMEDIATE. The tests shorten SQLite's busy
timeout to 0.5 s and hold each clock write 0.15 s, so eight concurrent observers exceed it without the turn.
"""
import sqlite3
import sys
from contextlib import closing
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import http_auth  # noqa: E402
from http_auth import RecordStore  # noqa: E402
from http_authority import clock_state  # noqa: E402


class _Connection:
    """A sqlite3 connection whose busy timeout is 0.5 s, whatever the store asks for."""

    def __init__(self, inner):
        self._inner = inner

    def execute(self, sql, *args):
        if sql.startswith('PRAGMA busy_timeout'):
            sql = 'PRAGMA busy_timeout = 500'
        return self._inner.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __setattr__(self, name, value):
        if name == '_inner':
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)


class _Sqlite:
    def __init__(self):
        self.Row = sqlite3.Row
        self.OperationalError = sqlite3.OperationalError

    def connect(self, *args, **kwargs):
        kwargs['timeout'] = 0.5
        return _Connection(sqlite3.connect(*args, **kwargs))

    def __getattr__(self, name):
        return getattr(sqlite3, name)


class ClockWriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json.records.sqlite3'
        self.store = RecordStore(self.path)
        patcher = mock.patch.object(http_auth, 'sqlite3', _Sqlite())
        patcher.start()
        self.addCleanup(patcher.stop)
        real_observe = RecordStore._observe
        self.commits = []

        def slow_observe(store, connection, now):
            time.sleep(0.15)
            self.commits.append(now)
            return real_observe(store, connection, now)
        patcher = mock.patch.object(RecordStore, '_observe', slow_observe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_threads(self, moments):
        errors, results = [], []
        start = threading.Barrier(len(moments))

        def observe(moment):
            start.wait()
            try:
                results.append(self.store.monotonic_now(moment))   # one store, as a service holds
            except Exception as error:          # noqa: BLE001 - the test reports what escaped
                errors.append(error)
        threads = [threading.Thread(target=observe, args=(moment,)) for moment in moments]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        return errors, results

    def test_eight_concurrent_observations_never_run_out_the_busy_timeout(self):
        base = time.time()
        moments = [base + i * 0.001 for i in range(8)]
        errors, results = self.run_threads(moments)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        for moment, result in zip(sorted(moments), sorted(results)):
            self.assertGreaterEqual(result, moment)
        # closing(): sqlite3's own context manager commits but never closes, and on Windows the open file then
        # cannot be removed at cleanup (WinError 32; CI 47067819983, windows 3.13).
        with closing(sqlite3.connect(str(self.path))) as connection:
            self.assertEqual(clock_state(connection)['high_water'], max(moments))

    def test_an_observation_already_persisted_by_another_thread_is_not_written_again(self):
        moment = time.time()
        errors, results = self.run_threads([moment] * 6)
        self.assertEqual(errors, [])
        self.assertEqual(results, [moment] * 6)
        self.assertEqual(self.commits, [moment])


if __name__ == '__main__':
    unittest.main()
