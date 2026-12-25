"""helper/heavy-run.sh, the last round of review (kittrial-5bb.687.2 r4): how the command is launched, the time in
the log, and a hold that ends. tests/test_heavy_run_gate.py has the rest of the gate's tests.
"""
import calendar
import os
import shutil
import signal
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

KIT = Path(__file__).resolve().parents[1]
SCRIPT = KIT / 'helper' / 'heavy-run.sh'
LONG = 60       # how long a thing that must happen may take on a busy host

#: A nice(1) that reads its arguments as the one of uutils does (CI-1, ubuntu-26.04): until it meets a word without a
#: dash, every "-n" is joined with the word after it, also behind "--". "nice -n 10 -- -n 0 nice" runs "-n0".
UUTILS_NICE = '''#!/bin/bash
read_so_far=()
while [[ $1 == -* ]]; do
  if [ "$1" = -n ] && [ $# -gt 1 ]; then read_so_far+=("-n$2"); shift 2; else read_so_far+=("$1"); shift; fi
done
exec %s "${read_so_far[@]}" "$@"
'''

#: Read by bash before the script (BASH_ENV): the first look at the load finds 99, every later one finds 0.
LOAD_THAT_FALLS = '''
looks=0
read() {
  if [ "$2" != load ]; then builtin read "$@"; return; fi
  looks=$((looks + 1))
  if [ "$looks" -eq 1 ]; then load=99.00; else load=0.00; fi
}
'''


@unittest.skipUnless(os.name == 'posix' and shutil.which('flock') and shutil.which('bash'), 'needs POSIX, bash and flock(1)')
class HeavyRunLaunchTests(unittest.TestCase):

    def setUp(self):
        scratch = TemporaryDirectory(prefix='heavy-run-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.log = self.root / 'gate.log'
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        (self.root / 'slots').mkdir()

    def program(self, path, text):
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def run_gate(self, *command, **settings):
        kept = {key: value for key, value in os.environ.items()
                if not key.startswith('HEAVY_RUN_') and key not in ('SHELLOPTS', 'BASH_ENV')}
        kept.update(HOME=str(self.root), HEAVY_RUN_DIR=str(self.root / 'slots'), HEAVY_RUN_LOG=str(self.log),
                    HEAVY_RUN_POLL_SECONDS='1', HEAVY_RUN_MAX_LOAD='0')
        kept.update(settings)
        gate = subprocess.Popen(['bash', str(SCRIPT), *command], env=kept, cwd=str(self.root), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                                start_new_session=True)
        try:
            out, errors = gate.communicate(timeout=LONG)
        except subprocess.TimeoutExpired:
            os.killpg(gate.pid, signal.SIGKILL)
            self.fail('the gate did not end: ' + gate.communicate()[1])
        return subprocess.CompletedProcess(command, gate.returncode, out, errors)

    def test_a_command_that_starts_with_a_dash_runs_under_a_nice_that_reads_on_after_two_dashes(self):
        stub = '#!/bin/bash\necho "stub nice=$(nice) $*"\n'
        for name in ('-n', '--version', '--adjustment'):
            self.program(self.bin / name, stub)
        self.program(self.root / '-here' / '-n', stub)
        self.program(self.root / 'uutils' / 'nice', UUTILS_NICE % shutil.which('nice'))
        level = min(19, os.nice(0) + 10)
        for kind in ('own', 'uutils'):      # there is no directory "own": then it is the nice of this host
            path = os.pathsep.join([str(self.root / kind), str(self.bin), os.environ['PATH']])
            for name in ('-n', '--version', '--adjustment', '-here/-n'):
                with self.subTest(nice=kind, command=name):
                    done = self.run_gate(name, '0', 'nice', PATH=path)
                    self.assertEqual((done.returncode, done.stdout), (0, 'stub nice=%d 0 nice\n' % level), done.stderr)
                    self.assertTrue(self.log.read_text(encoding='utf-8').splitlines()[-2].endswith(': %s 0 nice' % name))
            # Without the directory of the stubs: found through a relative PATH entry that itself starts with a dash,
            # and not found at all. A gate that let nice read the name as an option would run touch.
            path = os.pathsep.join([str(self.root / kind), os.environ['PATH']])
            with self.subTest(nice=kind, command='-n in a relative directory'):
                done = self.run_gate('-n', '0', 'nice', PATH='-here' + os.pathsep + path)
                self.assertEqual((done.returncode, done.stdout), (0, 'stub nice=%d 0 nice\n' % level), done.stderr)
            with self.subTest(nice=kind, command='-n that does not exist'):
                done = self.run_gate('-n', '0', 'touch', 'ran', PATH=path)
                self.assertEqual(done.returncode, 127, done.stderr)
                self.assertFalse((self.root / 'ran').exists(), 'nice took the command for an option')

    @unittest.skipUnless(shutil.which('setsid'), 'needs setsid(1)')
    def test_job_control_from_the_environment_does_not_detach_the_command(self):
        ended = self.root / 'ended'
        # Its output is closed, so that only the gate itself can make this test wait for it.
        done = self.run_gate('bash', '-c', 'exec >&- 2>&-; sleep 1; echo > ended; exit 7', SHELLOPTS='monitor')
        in_time = ended.exists()
        end = time.monotonic() + LONG
        while not ended.exists() and time.monotonic() < end:
            time.sleep(0.05)        # a command left behind must not outlive its directory
        self.assertTrue(in_time, 'the gate ended before the command')
        self.assertEqual(done.returncode, 7, done.stderr)
        self.assertRegex(self.log.read_text(encoding='utf-8').splitlines()[-1], r' slot1 end rc=7$')

    def test_the_log_is_in_utc_whatever_the_time_zone(self):
        for zone in ('AHEAD-9', 'BEHIND+5'):      # POSIX rules, which need no time zone files
            with self.subTest(TZ=zone):
                # The command tells the time itself: this process may run under tools/clock_shift.
                done = self.run_gate('date', '+%s', TZ=zone)
                self.assertEqual(done.returncode, 0, done.stderr)
                for line in self.log.read_text(encoding='utf-8').splitlines()[-2:]:
                    stamp = calendar.timegm(time.strptime(line.split()[0], '%Y-%m-%dT%H:%M:%SZ'))
                    self.assertLess(abs(stamp - int(done.stdout)), LONG, line)

    @unittest.skipUnless(Path('/proc/loadavg').is_file(), 'needs /proc/loadavg')
    def test_a_hold_that_is_over_lets_the_command_run(self):
        probe = self.root / 'load.sh'
        probe.write_text(LOAD_THAT_FALLS)
        done = self.run_gate('echo', 'ran', BASH_ENV=str(probe), HEAVY_RUN_MAX_LOAD='60')
        self.assertEqual((done.returncode, done.stdout), (0, 'ran\n'), done.stderr)
        self.assertEqual(done.stderr.count('waiting to start: load 99, limit 60\n'), 1, done.stderr)


if __name__ == '__main__':
    unittest.main()
