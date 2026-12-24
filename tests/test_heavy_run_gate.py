"""helper/heavy-run.sh, the kit's limit on heavy runs on one shared host (kittrial-5bb.687.2).

The test holds slots itself, with flock on descriptors opened read-only, and runs the script beside them.
"""
import os
import re
import shutil
import signal
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None

KIT = Path(__file__).resolve().parents[1]
SCRIPT = KIT / 'helper' / 'heavy-run.sh'
LONG = 60       # how long a thing that must happen may take on a busy host
SHORT = 3       # how long a thing that must not happen is watched; the script looks every second

#: One run: it says that it started and in which slot, and ends when its name.go appears.
JOB = 'echo "$HEAVY_RUN_SLOT" > "$1.tmp"; mv "$1.tmp" "$1.started"; while [ ! -e "$1.go" ]; do sleep 0.1; done'


@unittest.skipUnless(os.name == 'posix' and fcntl and shutil.which('flock') and shutil.which('bash'), 'needs POSIX, bash and flock(1)')
@unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root can write a read-only directory')
class HeavyRunTests(unittest.TestCase):

    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'helper/heavy-run.sh does not exist')
        scratch = TemporaryDirectory(prefix='heavy-run-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.slots = self.root / 'slots'
        self.home = self.root / 'home'
        self.slots.mkdir()
        self.home.mkdir()
        self.addCleanup(self.slots.chmod, 0o755)

    def slot_files(self, count):
        for n in range(1, count + 1):
            (self.slots / ('slot%d' % n)).touch()

    def read_only(self):
        for path in self.slots.iterdir():
            path.chmod(0o444)
        self.slots.chmod(0o555)

    def hold(self, n):
        descriptor = os.open(self.slots / ('slot%d' % n), os.O_RDONLY)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = [descriptor]

        def release():
            while held:
                os.close(held.pop())
        self.addCleanup(release)
        return release

    def environment(self, **settings):
        kept = {key: value for key, value in os.environ.items() if not key.startswith('HEAVY_RUN_')}
        given = dict(HOME=str(self.home), HEAVY_RUN_DIR=str(self.slots), HEAVY_RUN_POLL_SECONDS='1',
                     HEAVY_RUN_MAX_LOAD='0')
        given.update(settings)
        return dict(kept, **{key: value for key, value in given.items() if value is not None})

    def run_gate(self, *command, **settings):
        return subprocess.run(['bash', str(SCRIPT), *command], env=self.environment(**settings), cwd=str(self.root),
                              capture_output=True, text=True, encoding='utf-8', timeout=LONG)

    def start_job(self, name, **settings):
        errors = open(self.root / (name + '.err'), 'wb')
        self.addCleanup(errors.close)
        job = subprocess.Popen(['bash', str(SCRIPT), 'bash', '-c', JOB, 'job', name], cwd=str(self.root),
                               env=self.environment(**settings), stderr=errors, start_new_session=True)

        def stop():
            try:
                os.killpg(job.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            job.wait(LONG)
        self.addCleanup(stop)
        return job

    def said(self, name):
        return (self.root / (name + '.err')).read_text(encoding='utf-8')

    def started(self, *names):
        return [name for name in names if (self.root / (name + '.started')).exists()]

    def wait_until(self, true, what):
        end = time.monotonic() + LONG
        while time.monotonic() < end:
            if true():
                return
            time.sleep(0.05)
        self.fail('not within %s s: %s' % (LONG, what))

    def let_go(self, name, job):
        (self.root / (name + '.go')).touch()
        self.assertEqual(job.wait(LONG), 0, self.said(name))

    def test_an_account_that_cannot_write_the_slots_waits_for_one_and_keeps_the_limit(self):
        self.slot_files(2)
        self.read_only()
        release_first, release_second = self.hold(1), self.hold(2)
        jobs = {name: self.start_job(name, HEAVY_RUN_SLOTS='2') for name in ('a', 'b')}
        for name, job in jobs.items():
            self.wait_until(lambda: 'all slots are busy' in self.said(name) or job.poll() is not None,
                            name + ' looked at the slots')
            self.assertIsNone(job.poll(), self.said(name))
        time.sleep(SHORT)
        self.assertEqual(self.started('a', 'b'), [], 'a run started while both slots were held')

        # One free slot, two waiting: exactly one of them runs, beside the other holder.
        release_first()
        self.wait_until(lambda: self.started('a', 'b'), 'a run in the released slot')
        time.sleep(SHORT)
        running = self.started('a', 'b')
        self.assertEqual(len(running), 1, 'three heavy runs at once with two slots')
        first, second = running[0], 'b' if running == ['a'] else 'a'
        self.assertEqual((self.root / (first + '.started')).read_text().strip(), '1')
        self.assertIsNone(jobs[second].poll(), self.said(second))

        # Its slot goes to the one still waiting; the second holder never let go.
        self.let_go(first, jobs[first])
        self.wait_until(lambda: self.started(second), 'the second run in the slot the first one left')
        self.assertEqual((self.root / (second + '.started')).read_text().strip(), '1')
        self.let_go(second, jobs[second])
        release_second()

        log = self.home / '.heavy-run.log'
        self.assertIn('log: %s\n' % log, self.said(first))
        lines = log.read_text(encoding='utf-8').splitlines()
        self.assertEqual([re.sub(r'^\S+Z \S+ (slot\d) (start|end rc=\d+).*$', r'\1 \2', line) for line in lines],
                         ['slot1 start', 'slot1 end rc=0'] * 2, lines)
        self.assertEqual(sorted(path.name for path in self.slots.iterdir()), ['slot1', 'slot2'])

    def test_without_a_slot_directory_nothing_runs_and_the_exit_code_is_2(self):
        for missing in (None, '', str(self.root / 'absent')):
            with self.subTest(HEAVY_RUN_DIR=missing):
                done = self.run_gate('touch', 'ran', HEAVY_RUN_DIR=missing)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn('HEAVY_RUN_DIR', done.stderr)
                self.assertFalse((self.root / 'ran').exists())
        self.assertFalse((self.root / 'absent').exists())

    def test_a_setting_that_is_no_number_or_no_command_is_a_usage_error(self):
        for settings in ({'HEAVY_RUN_SLOTS': '0'}, {'HEAVY_RUN_SLOTS': 'three'}, {'HEAVY_RUN_MAX_LOAD': '-1'},
                         {'HEAVY_RUN_MIN_MEM_GB': '1.5'}, {'HEAVY_RUN_POLL_SECONDS': '0'}):
            with self.subTest(**settings):
                done = self.run_gate('touch', 'ran', **settings)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(next(iter(settings)), done.stderr)
        self.assertFalse((self.root / 'ran').exists())
        self.assertEqual(self.run_gate().returncode, 2)

    def test_the_command_keeps_its_exit_code_and_output_and_learns_its_slot(self):
        self.slot_files(2)
        self.hold(1)
        for code in (0, 1, 7):
            with self.subTest(code=code):
                done = self.run_gate('bash', '-c', 'echo "slot=$HEAVY_RUN_SLOT nice=$(nice) $1"; exit %d' % code,
                                     'job', 'two  words')
                self.assertEqual(done.returncode, code, done.stderr)
                expected = min(19, os.nice(0) + 10)
                self.assertEqual(done.stdout, 'slot=2 nice=%d two  words\n' % expected)

    def test_the_log_setting_is_honoured(self):
        named = self.root / 'named.log'
        (self.slots / 'log').touch()
        done = self.run_gate('bash', '-c', 'exit 5', HEAVY_RUN_LOG=str(named))
        self.assertEqual(done.returncode, 5, done.stderr)
        self.assertIn('log: %s\n' % named, done.stderr)
        lines = named.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[0], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+ slot1 start: bash -c exit 5$')
        self.assertRegex(lines[1], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+ slot1 end rc=5$')
        self.assertEqual((self.slots / 'log').read_text(), '')
        self.assertFalse((self.home / '.heavy-run.log').exists())

        refused = self.run_gate('touch', 'ran', HEAVY_RUN_LOG=str(self.root / 'absent' / 'log'))
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertFalse((self.root / 'ran').exists())

    def test_the_shared_log_is_used_when_it_can_be_appended_to_and_is_never_created(self):
        self.assertEqual(self.run_gate('true').returncode, 0)
        self.assertFalse((self.slots / 'log').exists())
        own = (self.home / '.heavy-run.log').read_text(encoding='utf-8')
        self.assertEqual(len(own.splitlines()), 2)

        shared = self.slots / 'log'
        shared.write_text('earlier\n')
        done = self.run_gate('true')
        self.assertIn('log: %s\n' % shared, done.stderr)
        self.assertEqual(len(shared.read_text(encoding='utf-8').splitlines()), 3)
        self.assertEqual((self.home / '.heavy-run.log').read_text(encoding='utf-8'), own)

    def test_there_are_three_slots_by_default_and_a_missing_slot_file_is_made(self):
        self.slot_files(2)
        self.hold(1), self.hold(2)
        done = self.run_gate('bash', '-c', 'echo "$HEAVY_RUN_SLOT"')
        self.assertEqual((done.returncode, done.stdout), (0, '3\n'), done.stderr)
        self.hold(3)
        job = self.start_job('a')
        self.wait_until(lambda: 'all slots are busy' in self.said('a'), 'a looked at the slots')
        time.sleep(SHORT)
        self.assertEqual((job.poll(), self.started('a')), (None, []), self.said('a'))
        self.assertEqual(sorted(path.name for path in self.slots.iterdir()), ['slot1', 'slot2', 'slot3'])

    def test_no_slot_file_that_can_be_opened_is_an_error_and_not_an_endless_wait(self):
        self.read_only()
        done = self.run_gate('touch', 'ran')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn('no slot file can be opened', done.stderr)
        self.assertFalse((self.root / 'ran').exists())

    @unittest.skipUnless(Path('/proc/meminfo').is_file(), 'needs /proc/meminfo')
    def test_a_run_waits_for_memory(self):
        self.start_job('a', HEAVY_RUN_MIN_MEM_GB='99999999')
        self.wait_until(lambda: 'waiting to start' in self.said('a'), 'a waits for memory')
        time.sleep(SHORT)
        self.assertEqual(self.started('a'), [])
        self.assertIn('at least 99999999 wanted', self.said('a'))

    def test_the_script_names_no_installation(self):
        text = SCRIPT.read_text(encoding='utf-8')
        for fact in ('/data', '/home/', 'goomba', 'scratch'):
            self.assertNotIn(fact, text)


if __name__ == '__main__':
    unittest.main()
