"""kittrial-5bb.641: no scratch Dolt server outlives the module that started it.

The leak these pins close: ``tests/test_http_review_standards.py`` built an inline
``_RealStack(held.Members, fixes.Harness, rb.RealBdLabelAliasTests)`` whose class
body copied the fixture's ``_stop_server`` classmethod ALREADY BOUND to the base::

    _stop_server = rb.RealBdLabelAliasTests._stop_server

Every later ``cls._stop_server()`` then ran with the BASE as ``cls`` - whose
``server`` attribute is ``None``, because ``setUpClass`` ran with the subclass as
``cls`` and set ``server``/``_tmp`` on the subclass - so the guard at the top of
``_stop_server`` returned immediately and the scratch ``dolt sql-server`` was never
terminated. ``remove_scratch(cls._tmp)`` still removed the folder, the module
stayed green, and each full suite run left exactly one orphan behind (koopa saw 29,
~3.5 GiB RSS + ~5 GiB /dev/shm, parent pid 1).

Each pin runs the leaking construct in a CHILD process with its own scratch TMPDIR
and asserts that no ``dolt`` process whose arguments name that folder outlives the
child:

(a) a normal run: setUpClass, one no-op test, tearDownClass;
(b) setUpClass failing AFTER the server started (unittest skips tearDownClass);
(c) the child getting SIGTERM mid-test (the signal-handler path);
(d) the child exiting from inside a test (``sys.exit``) without tearDownClass.

On the unfixed tree each scenario leaves the server running; with the fixture
hardening (own process group + ``os.killpg`` stop, an idempotent ``atexit`` stop
registered by ``setUpClass``, and the base's own teardown/signal paths calling the
stop through the base's function instead of the shadowable class attribute) all
four leave nothing behind.
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import test_bd_label_aliases as rb
except ImportError:  # pragma: no cover - same guards as the fixture itself
    rb = None

KIT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent

#: The runner the child executes. It rebuilds the leaking construct verbatim -
#: the same MRO (Members, Harness, RealBdLabelAliasTests) and the same
#: bound-classmethod copy - so the pin bites the real defect, not an approximation.
RUNNER = '''
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])

import test_bd_label_aliases as rb
import test_claim_held as held
import test_http_review_fixes as fixes


class Leaked(held.Members, fixes.Harness, rb.RealBdLabelAliasTests):
    """The leaking shape: a bound-method copy shadowing the fixture's stop."""

    _stop_server = rb.RealBdLabelAliasTests._stop_server

    def runTest(self):
        pass


class SetupFailsAfterServer(Leaked):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        raise RuntimeError('planned: setUpClass failed after the server started')


scenario = sys.argv[3]
ready = sys.argv[4]
if scenario == 'normal':
    Leaked.setUpClass()
    open(ready, 'w').write('ready')
    Leaked.tearDownClass()
elif scenario == 'setup-fails':
    try:
        SetupFailsAfterServer.setUpClass()
    except RuntimeError:
        pass                      # unittest would now skip tearDownClass
    open(ready, 'w').write('ready')
elif scenario == 'sigterm':
    Leaked.setUpClass()
    open(ready, 'w').write('ready')
    time.sleep(300)               # the parent SIGTERMs us mid-sleep
elif scenario == 'sysexit':
    Leaked.setUpClass()
    open(ready, 'w').write('ready')
    sys.exit(3)                   # a test exiting without tearDownClass
'''

SCENARIOS = ('normal', 'setup-fails', 'sigterm', 'sysexit')


@unittest.skipIf(rb is None, 'fixture module unavailable (POSIX-only imports)')
@unittest.skipIf(getattr(rb, 'BD', None) is None,
                 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class FixtureDoltSurvivalTests(unittest.TestCase):
    """The child must not leave a dolt process naming its scratch folder behind."""

    READY_TIMEOUT = 120   # setUpClass: server start + bd init on a loaded host
    EXIT_TIMEOUT = 60

    def _survivors(self, folder):
        """Dolt sql-server processes whose arguments name ``folder``."""
        needle = str(folder).encode()
        found = []
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            try:
                with open('/proc/%s/cmdline' % entry, 'rb') as handle:
                    argv = handle.read()
            except OSError:
                continue
            if b'dolt' in argv and b'sql-server' in argv and needle in argv:
                found.append((int(entry), argv.decode(errors='replace')))
        return found

    def _kill(self, pids):
        """Stop only processes this test started (their argv names our folder)."""
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(2)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def _run_child(self, scenario):
        folder = Path(tempfile.mkdtemp(prefix='dolt-survival-'))
        self.addCleanup(lambda: self._kill([pid for pid, _ in self._survivors(folder)]))
        self.addCleanup(lambda: subprocess.run(['rm', '-rf', str(folder)], check=False))
        runner = folder / 'runner.py'
        runner.write_text(RUNNER, encoding='utf-8')
        ready = folder / 'ready'
        env = dict(os.environ, TMPDIR=str(folder))
        child = subprocess.Popen(
            [sys.executable, str(runner), str(KIT), str(TESTS), scenario, str(ready)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + self.READY_TIMEOUT
        while not ready.exists() and child.poll() is None and time.time() < deadline:
            time.sleep(0.5)
        if scenario == 'sigterm' and child.poll() is None:
            self.assertTrue(ready.exists(),
                            'child never finished setUpClass; cannot test the SIGTERM path')
            child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=self.EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=self.EXIT_TIMEOUT)
            self.fail('child did not exit within %ss' % self.EXIT_TIMEOUT)
        survivors = self._survivors(folder)
        self.addCleanup(lambda: self._kill([pid for pid, _ in self._survivors(folder)]))
        self.assertEqual([], survivors,
                         'dolt processes outlived the child (%s scenario): %s'
                         % (scenario, [argv for _, argv in survivors]))

    def test_a_normal_run_leaves_no_server_behind(self):
        self._run_child('normal')

    def test_b_setupclass_failure_after_server_start_leaves_no_server_behind(self):
        self._run_child('setup-fails')

    def test_c_child_sigterm_leaves_no_server_behind(self):
        self._run_child('sigterm')

    def test_d_child_sysexit_without_teardown_leaves_no_server_behind(self):
        self._run_child('sysexit')


if __name__ == '__main__':
    unittest.main()
