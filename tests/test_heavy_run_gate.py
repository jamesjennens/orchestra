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
SLOW_POLL = 60  # seconds between two looks, for a wait that a signal has to break off
AT_ONCE = 20    # how long the end of such a wait may take on a busy host: well within one SLOW_POLL

#: One run: it says its pid, that it started and in which slot, and ends when its name.go appears.
JOB = 'echo $$ > "$1.pid"; echo "$HEAVY_RUN_SLOT" > "$1.tmp"; mv "$1.tmp" "$1.started"; while [ ! -e "$1.go" ]; do sleep 0.1; done'

#: Read by bash before the script (BASH_ENV). It counts the script's own steps, from AFTER on, and sends the script
#: SIGNAL just before step STEP. It then notes whether the script had a trap for it and had started anything yet.
PROBE = '''
probe_step=0
probe() {
  [ "$BASHPID" = "$$" ] || return 0
  [ "$probe_step" -gt 0 ] || case $1 in $AFTER*) ;; *) return 0 ;; esac
  probe_step=$((probe_step + 1))
  [ "$probe_step" -eq "$STEP" ] || return 0
  echo "${probe_trap:+trapped} ${probe_jobs:+launched} at: $1" > "$SENT"
  kill -s "$SIGNAL" "$$"
}
set -T
trap 'probe_command=$BASH_COMMAND; probe_trap=$(trap -p "$SIGNAL"); probe_jobs=$(jobs -p); probe "$probe_command"' DEBUG
'''


def default_signals():
    """A test run started in the background or under nohup ignores these, and a shell cannot trap an ignored signal."""
    for number in (signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)


def alive(pid):
    try:
        state = Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != 'Z'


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

    def start_job(self, name, script=JOB, **settings):
        errors = open(self.root / (name + '.err'), 'wb')
        self.addCleanup(errors.close)
        job = subprocess.Popen(['bash', str(SCRIPT), 'bash', '-c', script, 'job', name], cwd=str(self.root),
                               env=self.environment(**settings), stderr=errors, start_new_session=True,
                               preexec_fn=default_signals)

        def stop():
            # The command has a process group of its own, so killing the gate's group alone would leave it.
            for group in [job.pid, *self.pids(name)]:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            job.wait(LONG)
        self.addCleanup(stop)
        return job

    def pids(self, name):
        path = self.root / (name + '.pid')
        return [int(pid) for pid in path.read_text().split()] if path.exists() else []

    def said(self, name):
        return (self.root / (name + '.err')).read_text(encoding='utf-8')

    def started(self, *names):
        return [name for name in names if (self.root / (name + '.started')).exists()]

    def wait_until(self, true, what, limit=LONG):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if true():
                return
            time.sleep(0.05)
        self.fail('not within %s s: %s' % (limit, what))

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
        self.assertRegex(lines[0], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+ slot1 start pid=\d+ child=\d+: bash -c exit 5$')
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

    def test_a_command_that_starts_with_a_dash_is_not_an_option_of_nice(self):
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for name in ('-n', '--version'):
            stub = bin_dir / name
            stub.write_text('#!/bin/bash\necho "stub nice=$(nice) $*"\n')
            stub.chmod(0o755)
        path = '%s%s%s' % (bin_dir, os.pathsep, os.environ['PATH'])
        expected = 'stub nice=%d 0 nice\n' % min(19, os.nice(0) + 10)
        for name in ('-n', '--version'):
            with self.subTest(command=name):
                done = self.run_gate(name, '0', 'nice', PATH=path)
                self.assertEqual((done.returncode, done.stdout), (0, expected), done.stderr)

    @unittest.skipUnless(Path('/proc/self/stat').is_file(), 'needs /proc')
    def test_a_signal_to_the_gate_ends_the_command_and_is_logged(self):
        # The command and a child of its own; only the gate itself is sent the signal. The child is in the
        # foreground: a shell makes its background children ignore INT.
        script = ('bash -c \'echo $PPID $$ > "$1.pid.tmp"; mv "$1.pid.tmp" "$1.pid"; exec sleep 300\' child "$1"; '
                  'exit 0')
        for name in ('TERM', 'INT', 'HUP'):
            with self.subTest(signal=name):
                number = getattr(signal, 'SIG' + name)
                log = self.root / (name + '.log')
                job = self.start_job(name, script, HEAVY_RUN_LOG=str(log))
                self.wait_until(lambda: self.pids(name) and log.exists() and 'start' in log.read_text(), 'the command runs')
                command, child = self.pids(name)
                self.addCleanup(lambda pid=child: alive(pid) and os.kill(pid, signal.SIGKILL))
                os.kill(job.pid, number)
                self.wait_until(lambda: job.poll() is not None, 'the gate ends on ' + name)
                self.assertEqual(job.returncode, 128 + number, self.said(name))
                end = time.monotonic() + SHORT
                while (alive(command) or alive(child)) and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertEqual((alive(command), alive(child)), (False, False), 'a process outlived the gate')
                lines = log.read_text(encoding='utf-8').splitlines()
                self.assertEqual(len(lines), 2, lines)
                self.assertRegex(lines[1], r' slot1 end rc=%d \(signal\)$' % (128 + number))

    def children(self, pid):
        return [int(child) for child in Path('/proc/%d/task/%d/children' % (pid, pid)).read_text().split()]

    def ends_at_once(self, job, name, number):
        """The waiting gate is sent the signal: it ends within one look, and its sleep with it."""
        self.wait_until(lambda: self.children(job.pid), 'the gate sleeps')
        time.sleep(0.2)
        sleeping = self.children(job.pid)
        os.kill(job.pid, number)
        try:
            job.wait(AT_ONCE)
        except subprocess.TimeoutExpired:
            os.killpg(job.pid, signal.SIGKILL)      # it must not hold up the next signal's turn
            job.wait(LONG)
            self.fail('%s did not end the waiting gate: %s' % (name, self.said(name)))
        self.assertEqual(job.returncode, 128 + number, self.said(name))
        self.assertTrue(sleeping)
        self.wait_until(lambda: not any(map(alive, sleeping)), 'the sleep of the gate is gone', AT_ONCE)
        self.assertEqual(self.started(name), [], 'the command ran')

    @unittest.skipUnless(Path('/proc/self/stat').is_file(), 'needs /proc')
    def test_a_signal_ends_a_gate_that_waits_for_a_slot(self):
        self.slot_files(1)
        for name in ('INT', 'TERM', 'HUP'):
            with self.subTest(signal=name):
                release = self.hold(1)
                job = self.start_job(name, HEAVY_RUN_SLOTS='1', HEAVY_RUN_POLL_SECONDS=str(SLOW_POLL))
                self.wait_until(lambda: 'all slots are busy' in self.said(name), 'the gate waits')
                try:
                    self.ends_at_once(job, name, getattr(signal, 'SIG' + name))
                finally:
                    release()
                after = self.run_gate('bash', '-c', 'echo "$HEAVY_RUN_SLOT"', HEAVY_RUN_SLOTS='1')
                self.assertEqual((after.returncode, after.stdout), (0, '1\n'), after.stderr)
                self.assertNotIn('busy', after.stderr)
                self.assertEqual(self.started(name), [], 'the command ran after all')

    @unittest.skipUnless(Path('/proc/meminfo').is_file(), 'needs /proc/meminfo')
    def test_a_signal_ends_a_gate_that_waits_for_memory_and_frees_its_slot(self):
        for name in ('INT', 'TERM', 'HUP'):
            with self.subTest(signal=name):
                job = self.start_job(name, HEAVY_RUN_SLOTS='1', HEAVY_RUN_POLL_SECONDS=str(SLOW_POLL),
                                     HEAVY_RUN_MIN_MEM_GB='99999999')
                self.wait_until(lambda: 'waiting to start' in self.said(name), 'the gate waits')
                self.ends_at_once(job, name, getattr(signal, 'SIG' + name))
                after = self.run_gate('true', HEAVY_RUN_SLOTS='1')
                self.assertEqual(after.returncode, 0, after.stderr)
                self.assertNotIn('busy', after.stderr)

    def signal_at(self, step, name, after=''):
        """One run that is sent the signal just before one of its steps: what the probe noted, code, log, ran."""
        for old in ('sent', 'ran', 'at.log'):
            (self.root / old).unlink(missing_ok=True)
        probe = self.root / 'probe.sh'
        probe.write_text(PROBE)
        done = subprocess.run(
            ['bash', str(SCRIPT), 'bash', '-c', 'unset BASH_ENV; echo ran > ran; sleep 0.3; echo done > ran'],
            env=self.environment(HEAVY_RUN_SLOTS='1', HEAVY_RUN_LOG=str(self.root / 'at.log'), BASH_ENV=str(probe),
                                 STEP=str(step), SIGNAL=name, AFTER=after, SENT=str(self.root / 'sent')),
            cwd=str(self.root), capture_output=True, text=True, encoding='utf-8', timeout=LONG, preexec_fn=default_signals)
        read = [path.read_text().strip() if path.exists() else '' for path in
                (self.root / 'sent', self.root / 'at.log', self.root / 'ran')]
        return read[0], done.returncode, read[1], read[2], done.stderr

    def test_a_signal_before_the_launch_means_that_the_command_never_starts(self):
        # INT at every step from the start of the script; TERM and HUP from the moment the slot is taken.
        for name, after in (('INT', ''), ('TERM', 'say "running in slot'), ('HUP', 'say "running in slot')):
            number = getattr(signal, 'SIG' + name)
            trapped = 0
            for step in range(1, 1000):
                sent, code, log, ran, errors = self.signal_at(step, name, after)
                self.assertTrue(sent, 'the script ended before step %d: %s' % (step, errors))
                if 'launched' in sent.split(' at: ')[0]:
                    break
                with self.subTest(signal=name, step=step, sent=sent):
                    # Before the trap is there, the signal ends bash itself.
                    ends = (128 + number,) if sent.startswith('trapped') else (128 + number, -number)
                    trapped += sent.startswith('trapped')
                    self.assertIn(code, ends, errors)
                    self.assertEqual((log, ran), ('', ''), 'the command was started')
            self.assertGreater(trapped, 0, 'the probe never met the trap for ' + name)

    @unittest.skipUnless(shutil.which('setsid'), 'needs setsid(1)')
    def test_a_signal_that_the_launch_cannot_take_yet_still_stops_the_command(self):
        # Between fork and exec bash makes a background process ignore INT. The stand-in stays in that state for as
        # long as the test needs: it says that it is there, and goes on to the real setsid only when told.
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        stub = bin_dir / 'setsid'
        stub.write_text('#!/bin/bash\ntrap "" INT TERM HUP\necho $$ > "$LAUNCH.launching"\n'
                        'while [ ! -e "$LAUNCH.go" ]; do sleep 0.05; done\nexec %s "$@"\n' % shutil.which('setsid'))
        stub.chmod(0o755)
        path = '%s%s%s' % (bin_dir, os.pathsep, os.environ['PATH'])
        for name in ('INT', 'TERM', 'HUP'):
            with self.subTest(signal=name):
                number = getattr(signal, 'SIG' + name)
                launching = self.root / (name + '.launching')
                job = self.start_job(name, 'touch "$1.started"', PATH=path, LAUNCH=str(self.root / name))
                self.wait_until(lambda: launching.exists() and launching.read_text().strip(), 'the launch')
                os.kill(job.pid, number)
                end = time.monotonic() + AT_ONCE
                while alive(int(launching.read_text())) and time.monotonic() < end:
                    time.sleep(0.05)
                (self.root / (name + '.go')).touch()
                self.wait_until(lambda: job.poll() is not None, 'the gate ends')
                self.assertEqual(job.returncode, 128 + number, self.said(name))
                self.assertEqual(self.started(name), [], 'the command ran')

    def test_the_gate_waits_for_a_command_that_handles_the_signal(self):
        log = self.root / 'handled.log'
        script = ('trap \'sleep 0.4; echo handled > "$1.handled"; exit 0\' TERM; echo $$ > "$1.pid"; '
                  'while :; do sleep 0.05; done')
        job = self.start_job('a', script, HEAVY_RUN_LOG=str(log))
        self.wait_until(lambda: self.pids('a') and log.exists() and 'start' in log.read_text(), 'the command runs')
        os.kill(job.pid, signal.SIGTERM)
        self.wait_until(lambda: job.poll() is not None, 'the gate ends')
        self.assertTrue((self.root / 'a.handled').exists(), 'the gate ended before the command')
        self.assertEqual(job.returncode, 143, self.said('a'))
        lines = log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[1], r' slot1 end rc=0 \(signal\)$')

    def test_two_signals_to_the_group_of_a_waiting_gate_end_it(self):
        # The second one finds the gate, and whatever it has started, in the middle of handling the first one.
        self.slot_files(1)
        self.hold(1)
        for name in ('INT', 'TERM', 'HUP'):
            for turn in range(8):
                with self.subTest(signal=name, turn=turn):
                    number, job_name = getattr(signal, 'SIG' + name), '%s%d' % (name, turn)
                    job = self.start_job(job_name, HEAVY_RUN_SLOTS='1', HEAVY_RUN_POLL_SECONDS=str(SLOW_POLL))
                    self.wait_until(lambda: 'all slots are busy' in self.said(job_name), 'the gate waits')
                    os.killpg(job.pid, number)
                    time.sleep(0.0002 * (turn + 1))
                    os.killpg(job.pid, number)
                    try:
                        job.wait(AT_ONCE)
                    except subprocess.TimeoutExpired:
                        self.fail('the gate goes on waiting: ' + self.said(job_name))
                    self.assertEqual(job.returncode, 128 + number, self.said(job_name))

    def test_two_signals_at_once_do_not_make_the_gate_leave_before_the_command(self):
        script = ('trap "" TERM INT HUP; echo $$ > "$1.pid"; for i in {1..30}; do sleep 0.05; done; '
                  ' echo done > "$1.done"; exit 4')
        # One pair in about eight meets the narrow moment, so there are forty, in gates that run side by side.
        for batch in range(4):
            jobs = {}
            for turn in range(10):
                name = 'twice%d-%d' % (batch, turn)
                jobs[name] = self.start_job(name, script, HEAVY_RUN_SLOTS='10', HEAVY_RUN_LOG=str(self.root / (name + '.log')))
            for turn, (name, job) in enumerate(jobs.items()):
                log = self.root / (name + '.log')
                self.wait_until(lambda: self.pids(name) and log.exists() and 'start' in log.read_text(), 'the command runs')
                os.kill(job.pid, signal.SIGHUP)
                time.sleep(0.00001 * turn)
                os.kill(job.pid, signal.SIGTERM)
            for name, job in jobs.items():
                with self.subTest(name=name):
                    self.wait_until(lambda: job.poll() is not None, 'the gate ends')
                    self.assertTrue((self.root / (name + '.done')).exists(), 'the gate left before the command')
                    self.assertIn(job.returncode, (129, 143), self.said(name))
                    self.assertRegex((self.root / (name + '.log')).read_text(encoding='utf-8').splitlines()[-1],
                                     r' slot\d+ end rc=4 \(signal\)$')

    @unittest.skipUnless(Path('/proc/meminfo').is_file(), 'needs /proc/meminfo')
    def test_an_int_while_a_helper_of_the_gate_lingers_is_not_lost(self):
        # Each stand-in closes its output and lives on for a moment. Bash loses an INT there in a $(...).
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for tool in ('date', 'id', 'cut', 'awk', 'flock'):
            stub = bin_dir / tool
            stub.write_text('#!/bin/bash\n%s "$@"; code=$?\nif [ "$LINGER" = %s ]; then exec >&-; touch "$LINGERS"; sleep 0.4; fi\n'
                            'exit $code\n' % (shutil.which(tool), tool))
            stub.chmod(0o755)
        path = '%s%s%s' % (bin_dir, os.pathsep, os.environ['PATH'])
        for tool in ('date', 'id', 'cut', 'awk', 'flock'):
            with self.subTest(lingers=tool):
                at = self.root / (tool + '.lingers')
                job = self.start_job(tool, 'echo $$ > "$1.pid"; sleep 1.5; touch "$1.started"', PATH=path, LINGER=tool,
                                     LINGERS=str(at), HEAVY_RUN_MIN_MEM_GB='1', HEAVY_RUN_MAX_LOAD='999999')
                # A tool that the gate does not use never lingers: then the command itself is the moment.
                self.wait_until(lambda: at.exists() or self.pids(tool), 'the moment')
                time.sleep(0.1)
                os.kill(job.pid, signal.SIGINT)
                self.wait_until(lambda: job.poll() is not None, 'the gate ends')
                self.assertEqual(job.returncode, 130, self.said(tool))
                self.assertEqual(self.started(tool), [], 'the command ran to its end')

    @unittest.skipUnless(Path('/proc/self/stat').is_file(), 'needs /proc')
    def test_without_setsid_the_command_itself_is_signalled(self):
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for tool in ('bash', 'date', 'flock', 'id', 'nice', 'sleep', 'cut', 'awk'):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        for name in ('INT', 'TERM', 'HUP'):
            with self.subTest(signal=name):
                number, log = getattr(signal, 'SIG' + name), self.root / (name + '.log')
                job = self.start_job(name, 'echo $$ > "$1.pid"; exec sleep 5', PATH=str(bin_dir), HEAVY_RUN_LOG=str(log))
                self.wait_until(lambda: self.pids(name) and log.exists() and 'start' in log.read_text(), 'the command runs')
                self.assertNotEqual(os.getpgid(self.pids(name)[0]), self.pids(name)[0])
                os.kill(job.pid, number)
                self.wait_until(lambda: job.poll() is not None, 'the gate ends')
                self.assertEqual(job.returncode, 128 + number, self.said(name))
                self.assertFalse(alive(self.pids(name)[0]))
                self.assertRegex(log.read_text().splitlines()[-1], r' slot1 end rc=%d \(signal\)$' % (128 + number))

    @unittest.skipUnless(Path('/proc/meminfo').is_file(), 'needs /proc/meminfo')
    def test_the_sleep_of_a_killed_gate_holds_neither_its_slot_nor_its_output(self):
        self.slot_files(1)
        job = subprocess.Popen(['bash', str(SCRIPT), 'true'], cwd=str(self.root), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, start_new_session=True, env=self.environment(
                                   HEAVY_RUN_SLOTS='1', HEAVY_RUN_MIN_MEM_GB='99999999', HEAVY_RUN_POLL_SECONDS='5'))
        self.addCleanup(job.stdout.close)
        self.wait_until(lambda: self.children(job.pid), 'the gate sleeps')
        time.sleep(0.3)
        sleeping = self.children(job.pid)
        job.kill()
        said = job.communicate(timeout=LONG)[0].decode()
        try:
            self.hold(1)
        except BlockingIOError:
            self.fail('the sleep holds the slot')
        self.assertIn('waiting to start', said)
        self.assertTrue(any(map(alive, sleeping)), 'the sleep was over before the test could look')

    def test_a_closed_stdin_is_dev_null_for_the_command(self):
        for script, expected in (('cat; echo "rc=$?"', 'rc=0\n'),
                                 ('[ /proc/self/fd/0 -ef /dev/null ]; echo "null=$?"', 'null=0\n')):
            with self.subTest(script=script):
                done = subprocess.run(['bash', '-c', 'exec bash "$@" <&-', 'closed', str(SCRIPT), 'bash', '-c', script],
                                      env=self.environment(), cwd=str(self.root), capture_output=True, text=True,
                                      encoding='utf-8', timeout=LONG)
                self.assertEqual((done.returncode, done.stdout), (0, expected), done.stderr)

    def test_the_command_reads_the_stdin_of_the_gate(self):
        done = subprocess.run(['bash', str(SCRIPT), 'cat'], env=self.environment(), cwd=str(self.root), input='given\n',
                              capture_output=True, text=True, encoding='utf-8', timeout=LONG)
        self.assertEqual((done.returncode, done.stdout), (0, 'given\n'), done.stderr)

    def test_the_start_line_names_the_gate_and_the_command(self):
        done = self.run_gate('bash', '-c', 'echo $PPID $$')
        gate, command = done.stdout.split()
        start = (self.home / '.heavy-run.log').read_text(encoding='utf-8').splitlines()[0]
        self.assertIn(' slot1 start pid=%s child=%s: bash -c ' % (gate, command), start)

    def test_a_refused_run_without_a_slot_file_leaves_no_log_file(self):
        self.read_only()
        named = self.root / 'named.log'
        for settings, log in (({}, self.home / '.heavy-run.log'), ({'HEAVY_RUN_LOG': str(named)}, named)):
            with self.subTest(**settings):
                done = self.run_gate('touch', 'ran', **settings)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertFalse((self.root / 'ran').exists())
                self.assertFalse(log.exists(), 'a log file was made')

    def test_a_slot_that_is_a_symbolic_link_is_skipped_and_its_target_never_locked(self):
        outside = self.root / 'outside'
        outside.touch()
        (self.slots / 'slot1').symlink_to(outside)
        (self.slots / 'slot2').touch()
        done = self.run_gate('bash', '-c', 'flock -n "$1" true; echo "slot=$HEAVY_RUN_SLOT outside=$?"', 'job', str(outside),
                             HEAVY_RUN_SLOTS='2')
        self.assertEqual((done.returncode, done.stdout), (0, 'slot=2 outside=0\n'), done.stderr)
        named = [line for line in done.stderr.splitlines() if str(self.slots / 'slot1') in line]
        self.assertEqual(len(named), 1, done.stderr)
        self.assertIn('symbolic link', named[0])

    def test_fewer_slot_files_than_configured_give_one_warning(self):
        self.slot_files(2)
        whole = self.run_gate('true', HEAVY_RUN_SLOTS='2')
        self.assertEqual((whole.returncode, whole.stderr.count('WARN')), (0, 0), whole.stderr)
        # The second one, so that the first is free and taken at once: the warning must come all the same.
        (self.slots / 'slot2').chmod(0)
        done = self.run_gate('true', HEAVY_RUN_SLOTS='2')
        self.assertEqual(done.returncode, 0, done.stderr)
        warned = [line for line in done.stderr.splitlines() if 'WARN' in line]
        self.assertEqual(len(warned), 1, done.stderr)
        self.assertIn('only 1 of 2 slot files', warned[0])

    def test_the_script_names_no_installation(self):
        text = SCRIPT.read_text(encoding='utf-8')
        for fact in ('/data', '/home/', 'goomba', 'scratch'):
            self.assertNotIn(fact, text)


if __name__ == '__main__':
    unittest.main()
