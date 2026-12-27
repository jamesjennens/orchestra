"""The DONE watch, hardened (kittrial-htp8): what an interrupt, a broken cleanup or a second thread may not do to it.

The fixtures are those of test_donewatch.py: temporary trees, a fake sudo, signals sent at chosen moments. A test that
sends a signal, or that needs to know how many threads there are, runs in an interpreter of its own.
"""
import contextlib
import errno
import functools
import gc
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT / 'tests'))
import test_donewatch as base  # the module, not its names: its test classes must not run here once more

donewatch, NEEDS_POSIX = base.donewatch, base.NEEDS_POSIX
NEEDS_PROC = unittest.skipUnless(os.path.isdir('/proc/self/fd'), 'the look of the own user needs /proc')
ALONE = False  # True only in an interpreter that runs alone()


def alone(name, report):
    """In a fresh interpreter: runs the one test ``name`` in it, and writes what came of it to ``report``."""
    global ALONE
    ALONE, me, threads, result = True, os.getpid(), threading.active_count(), unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromName(name, sys.modules[__name__]).run(result)
    if os.getpid() != me:  # a forked child came back into its parent's code: the report is not its to write
        os._exit(1)
    Path(report).write_text(json.dumps({
        'threads': threads, 'ran': result.testsRun, 'skipped': len(result.skipped),
        'failed': [(str(case), trace) for case, trace in result.failures + result.errors]}), encoding='utf-8')


def run_python(folder, arguments, path=(), limit=300):
    """``(exit code, all it printed)`` of another interpreter; it ends at the limit."""
    path = [str(p) for p in path] + [str(KIT), str(KIT / 'tests')] + \
        [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]
    with open(Path(folder) / 'output', 'w+b') as output:  # not a pipe: a child left over would hold it open
        try:
            ended = subprocess.run([sys.executable, '-B'] + arguments, cwd=str(KIT), stdin=subprocess.DEVNULL,
                                   env=dict(os.environ, PYTHONPATH=os.pathsep.join(path)), timeout=limit,
                                   stdout=output, stderr=subprocess.STDOUT).returncode
        except subprocess.TimeoutExpired:
            ended = 'stopped at the limit'
        output.seek(0)
        return ended, output.read().decode('utf-8', 'replace')


def in_fresh_interpreter(test):
    """As the decorator of the same name in test_donewatch.py, for the tests of this module."""
    @functools.wraps(test)
    def outside(self):
        if ALONE:
            return test(self)
        folder = Path(tempfile.mkdtemp(prefix='dw'))
        self.addCleanup(shutil.rmtree, folder, True)
        report = folder / 'report.json'
        ended, said = run_python(folder, [
            '-c', 'import sys, test_donewatch_hardening as t; t.alone(*sys.argv[1:])',
            '%s.%s' % (type(self).__name__, test.__name__), str(report)])
        self.assertTrue(report.exists(), 'no report from the interpreter (%s): %s' % (ended, said))
        found = json.loads(report.read_text(encoding='utf-8'))
        for case, trace in found.pop('failed'):
            with self.subTest(alone=case):
                self.fail(trace)
        self.assertEqual(({'threads': 1, 'ran': 1, 'skipped': 0}, 0), (found, ended), said)
    return outside


@contextlib.contextmanager
def helper_thread():
    """One more thread, which does nothing and blocks no signal, as a library may start one."""
    def count():
        return len(os.listdir('/proc/self/task')) if os.path.isdir('/proc/self/task') else threading.active_count()
    done, before = threading.Event(), count()
    thread = threading.Thread(target=done.wait, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()
        until = time.monotonic() + 10
        while count() > before and time.monotonic() < until:  # the system may list it a moment longer
            time.sleep(0.001)


@contextlib.contextmanager
def recorded_programs():
    """The programs started meanwhile. They are held here, so that nothing closes a pipe of theirs by chance."""
    made, real = [], subprocess.Popen

    def start(*args, **more):
        made.append(real(*args, **more))
        return made[-1]
    with mock.patch.object(subprocess, 'Popen', start):
        yield made


@contextlib.contextmanager
def no_collection():
    """What is left open must not be closed by a garbage collection that happens to come in time."""
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@contextlib.contextmanager
def usual_sigchld():
    yield


#: The two ways in which this program can have been started.
SIGCHLD = {'usual': usual_sigchld, 'ignored': base.ignored_sigchld}


class Case(unittest.TestCase):
    def setUp(self):
        base.needs_program(self)

    def left_of(self, programs):
        """The numbers of those that nobody reaped; now they are ended, and their pipes are closed."""
        found = [p.pid for p in programs if not base.is_reaped(p.pid)]
        for program in programs:
            if program.pid in found:
                os.kill(program.pid, signal.SIGKILL)
                os.waitpid(program.pid, 0)
                program.returncode = -9  # or it would still be waited for when it is dropped
        return found

    def closed(self, fds):
        """The same, sorted; now they are closed."""
        for fd in fds:
            os.close(fd)
        return sorted(fds)

    def fired(self, lines):
        return [' '.join(line.split()[2:5]) for line in lines if ' FIRED ' in line]

    def counts(self, lines, *names):
        return tuple(base.field(base.last_pass(lines), name) for name in names)


@NEEDS_POSIX
class LaneCallTests(Case):
    """The call for a lane user: C-R754-80, C-R754-81, and the way of a new program to its owner."""

    def lane(self, **more):
        rig = base.Rig(self, users=['lane1', 'lane2'], **more)
        watcher = rig.watcher()
        for user in ('lane1', 'lane2'):
            folder = rig.folder(user, 'a')
            rig.touch(os.path.join(folder, 'DONE-a'))
            watcher.add(user, folder, 'DONE-a')
        return rig, watcher

    @in_fresh_interpreter
    def test_a_mask_that_fails_once_after_a_call_is_one_error_whatever_comes_later(self):
        """C-R754-80: with SIGCHLD ignored, that failure was suppressed, and a second attempt hid it."""
        def the_second(count):  # the first is for the start of the call
            tried.append(count)
            if count == 2:
                raise ValueError
        for how, sigchld in SIGCHLD.items():
            with self.subTest(sigchld=how):
                tried, mask, before = [], base.blocked(), base.open_fds()
                rig, watcher = self.lane()
                with sigchld(), base.mask_calls(the_second):
                    was = signal.getsignal(signal.SIGCHLD)
                    watcher.run_pass()
                    self.assertEqual((was, mask), (signal.getsignal(signal.SIGCHLD), base.blocked()))
                self.assertEqual(['FIRED done lane2'], self.fired(rig.lines), 'an answer without a sure mask counted')
                self.assertEqual(('2', '2', '2', '1'), self.counts(rig.lines, 'calls', 'launched', 'sudo', 'errors'))
                self.assertEqual(['lane1'], [w['user'] for w in watcher.watches()])
                self.assertIn(2, tried)
                self.assertEqual(before, base.open_fds())

    def check_the_mask_after_a_failure(self, rig, watcher, sigchld):
        """The mask cannot be put back at the first attempt: an error, but the next pass must not run masked."""
        mask, me, real, tried = base.blocked(), os.getpid(), signal.pthread_sigmask, []

        def masking(how, signals):
            if how == signal.SIG_SETMASK and os.getpid() == me:
                tried.append(1)
                if len(tried) == 1:
                    raise ValueError
            return real(how, signals)
        try:
            with sigchld(), mock.patch.object(signal, 'pthread_sigmask', masking):
                watcher.run_pass()
                self.assertEqual(mask, base.blocked(), 'an interrupt would never be delivered again')
                self.assertEqual('1', self.counts(rig.lines, 'errors')[0])
                said = ' LOOK-FAILED user=lane1 the signals cannot be held back'
                self.assertEqual(1, len([line for line in rig.lines if line.endswith(said)]), rig.lines)
                self.assertEqual(['lane1'], [w['user'] for w in watcher.watches()], 'an answer without a mask counted')
                watcher.run_pass()
                self.assertEqual(('0', []), (self.counts(rig.lines, 'errors')[0], watcher.watches()))
        finally:
            real(signal.SIG_SETMASK, mask)

    @in_fresh_interpreter
    def test_a_mask_that_is_not_put_back_at_once_after_a_call_is_an_error_and_does_not_stay(self):
        for how, sigchld in SIGCHLD.items():
            with self.subTest(sigchld=how):
                self.check_the_mask_after_a_failure(*self.lane(), sigchld)

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_a_mask_that_is_not_put_back_at_once_after_a_look_is_an_error_and_does_not_stay(self):
        for how, sigchld in SIGCHLD.items():
            with self.subTest(sigchld=how):
                rig = base.Rig(self, users=['lane1'])
                watcher, folder = rig.watcher(own_user='lane1'), rig.folder('lane1', 'a')
                rig.touch(os.path.join(folder, 'DONE-a'))
                watcher.add('lane1', folder, 'DONE-a')
                self.check_the_mask_after_a_failure(rig, watcher, sigchld)

    @in_fresh_interpreter
    def test_an_interrupt_from_the_start_never_leaves_the_cleanup_to_a_single_attempt_at_the_mask(self):
        """C-R754-81: Ctrl-C comes while the start is masked, and was raised as the mask was lifted for the call. That
        skipped the first attempt to put it back. If the only one left then fails, a second Ctrl-C meets no mask."""
        def the_second(count):
            tried.append(count)
            if count == 2:
                raise ValueError
        me, tried, lifted, restored, mask = os.getpid(), [], [], [], base.blocked()
        with base.ignored_sigchld(), base.stopping(signal.SIGINT), base.mask_calls(the_second), \
                base.signal_after(signal, 'signal', base.swap(signal.SIG_DFL), signal.SIGINT, lifted), \
                base.signal_after(signal, 'signal', base.swap(signal.SIG_IGN), signal.SIGINT, restored):
            stopped = base.raised(lambda: donewatch.Runner()(['/bin/true', '--'], 5))
            self.assertEqual((base.Stopped, signal.SIG_IGN), (stopped, signal.getsignal(signal.SIGCHLD)))
        self.assertEqual(me, os.getpid())
        self.assertEqual([True], lifted)
        self.assertEqual([True], restored, 'the cleanup was not masked')
        self.assertIn(2, tried)
        self.assertEqual(mask, base.blocked())

    @in_fresh_interpreter
    def test_an_interrupt_waits_until_a_new_program_has_an_owner(self):
        for name in base.INTERRUPTS:
            for how, sigchld in SIGCHLD.items():
                with self.subTest(name=name, sigchld=how), no_collection():
                    number, notes, runner = getattr(signal, name), [], donewatch.Runner()
                    mask, before, started = base.blocked(), base.open_fds(), time.monotonic()
                    with sigchld(), base.stopping(number), recorded_programs() as programs, \
                            base.signal_after(subprocess, 'Popen', lambda *_: True, number, notes):
                        stopped = base.raised(lambda: runner(['/bin/sleep', '30', '--'], 20))
                    unreaped, left = self.left_of(programs), self.closed(base.open_fds() - before)
                    self.assertEqual((base.Stopped, 1, [], [], {}, mask),
                                     (stopped, len(programs), unreaped, left, runner.left, base.blocked()))
                    self.assertEqual([True], notes, 'the start was not masked')
                    self.assertLess(time.monotonic() - started, 10)

    @in_fresh_interpreter
    def test_an_interrupt_at_any_line_of_a_call_leaves_no_program_and_no_descriptor(self):
        for how, sigchld in SIGCHLD.items():
            with self.subTest(sigchld=how), no_collection():
                sweep = base.Sweep(donewatch.guarded.__code__.co_filename, subprocess.__file__)
                mask = base.blocked()
                while True:
                    runner, before = donewatch.Runner(), base.open_fds()
                    with sigchld(), base.stopping(signal.SIGINT), recorded_programs() as programs:
                        was = signal.getsignal(signal.SIGCHLD)
                        stopped = base.raised(lambda: sweep.run(lambda: runner(['/bin/echo', 'x', '--'], 5)))
                        disposition = signal.getsignal(signal.SIGCHLD)
                    unreaped, left = self.left_of(programs), self.closed(base.open_fds() - before)
                    if not sweep.at:
                        break
                    self.assertEqual((base.Stopped, [], [], {}, was, mask),
                                     (stopped, unreaped, left, runner.left, disposition, base.blocked()), sweep.at)
                self.assertIsNone(stopped)
                self.assertGreater(len(sweep.places), 100)

    @in_fresh_interpreter
    def test_an_interrupt_ends_the_wait_for_a_call_soon_and_a_second_one_changes_nothing(self):
        """The wait is masked too: the second Ctrl-C comes as the call is being ended, and waits for that."""
        silent = ['/bin/sh', '-c', 'exec >&-; exec sleep 30', '--']  # no answer any more, and no end
        for name, argv in (('for the answer', ['/bin/sleep', '30', '--']), ('for the end', silent)):
            for how, sigchld in SIGCHLD.items():
                with self.subTest(wait=name, sigchld=how), no_collection():
                    runner, before, mask, notes = donewatch.Runner(), base.open_fds(), base.blocked(), []
                    first = subprocess.Popen(['/bin/sh', '-c', 'sleep 0.5; kill -INT %d' % os.getpid()])
                    with sigchld(), base.stopping(signal.SIGINT), recorded_programs() as programs, \
                            base.signal_after(os, 'kill', lambda _, n: n == signal.SIGKILL, signal.SIGINT, notes):
                        started = time.monotonic()
                        stopped = base.raised(lambda: runner(argv, 20))
                        took = time.monotonic() - started
                        first.wait()
                    unreaped, left = self.left_of(programs), self.closed(base.open_fds() - before)
                    self.assertEqual((base.Stopped, [], [], {}, mask),
                                     (stopped, unreaped, left, runner.left, base.blocked()))
                    self.assertEqual([True], notes, 'the ending of the call was not masked')
                    self.assertLess(took, 5)

    @in_fresh_interpreter
    def test_a_program_is_born_with_the_mask_of_whoever_started_this_one(self):
        """The start is masked, and the program must not notice: what blocks nothing passes nothing on."""
        for held in ([], [signal.SIGTERM]):
            with self.subTest(held=held):
                signal.pthread_sigmask(signal.SIG_BLOCK, held)
                self.addCleanup(signal.pthread_sigmask, signal.SIG_UNBLOCK, held)
                rig = base.Rig(self)
                body = '%s -B -c "import signal; print(sorted(map(int, signal.pthread_sigmask(signal.SIG_BLOCK, []))))"'
                rig.sudo.write_text('#!/bin/sh\nexec ' + body % sys.executable + '\n', encoding='utf-8')
                with mock.patch.object(donewatch, 'block', side_effect=donewatch.block) as masked:
                    answer = donewatch.Runner()([str(rig.sudo), '--'], 30)
                self.assertEqual((0, b'%s\n' % str(sorted(map(int, held))).encode('ascii')), answer)
                self.assertTrue(masked.called, 'the start was not masked')

    def faults(self):
        """What can break while a call is ended, by name: a patch, and whether the program's end is then seen."""
        real_popen = subprocess.Popen

        class Stream:
            """A pipe whose close reports an error after it has closed, as on Linux."""
            def __init__(self, stream):
                self.stream, self.fileno = stream, stream.fileno

            def close(self):
                self.stream.close()
                raise OSError(errno.EIO, 'close')

        def start(*args, **more):
            process = real_popen(*args, **more)
            process.stdout = Stream(process.stdout)
            return process

        def on_program(name, error):
            return mock.patch.object(real_popen, name, side_effect=error)
        return {'the close': (mock.patch.object(subprocess, 'Popen', start), True),
                'the wait': (on_program('wait', OSError(errno.EIO, 'wait')), False),
                'the wait breaks': (on_program('wait', RuntimeError('wait')), False),
                'the kill': (on_program('kill', PermissionError(errno.EPERM, 'kill')), False),
                'the kill breaks': (on_program('kill', RuntimeError('kill')), False)}

    def test_a_cleanup_step_that_fails_stops_none_of_the_others(self):
        argv = ['/bin/sleep', '30', '--']
        for name in self.faults():
            with self.subTest(name=name), no_collection():
                fault, seen_to_end = self.faults()[name]
                runner, before, made, answers = donewatch.Runner(), base.open_fds(), [], []
                with fault, recorded_programs() as programs:
                    base.raised(lambda: answers.append(runner(argv, 0.3)))
                    left, tracked = sorted(base.open_fds() - before), list(runner.left.values())
                    made.extend(programs)
                    again = base.raised(lambda: runner(argv, 0.3)) if name.startswith('the kill') else None
                    self.assertEqual(1, len(programs), 'a second call was made beside the first')
                reaped = base.is_reaped(made[0].pid)
                self.left_of(made)
                self.closed(base.open_fds() - before)
                self.assertIn(answers, ([], [None]))
                self.assertEqual([], left, 'the pipe was left open')
                self.assertEqual((seen_to_end, [] if seen_to_end else made), (reaped, tracked))
                self.assertIs(donewatch.NotLaunched if name.startswith('the kill') else None, again)

    def test_a_kill_that_is_refused_is_an_ordinary_timeout(self):
        """sudo is root's, so that is no error of this program: errors= counts it, and no line says that it broke."""
        fault, _ = self.faults()['the kill']
        rig, watcher = self.lane()
        rig.sudo.write_text('#!/bin/sh\n[ "$3" = lane1 ] && exec sleep 30\nshift 4\nexec "$@"\n', encoding='utf-8')
        watcher.call_timeout = 1
        with fault, recorded_programs() as programs:
            watcher.run_pass()
        self.assertEqual(1, len(self.left_of(programs)))
        self.assertEqual([], [line for line in rig.lines if ' LOOK-FAILED ' in line])
        self.assertEqual(('2', '2', '1'), self.counts(rig.lines, 'calls', 'launched', 'errors'))

    def test_a_close_that_fails_is_one_error_and_the_other_lane_is_still_looked_at(self):
        fault, _ = self.faults()['the close']
        rig, watcher = self.lane()
        rig.sudo.write_text('#!/bin/sh\n[ "$3" = lane1 ] && exec sleep 30\nshift 4\nexec "$@"\n', encoding='utf-8')
        watcher.call_timeout, before = 1, base.open_fds()
        real, seen = subprocess.Popen, []
        with fault, recorded_programs() as programs:
            broken = subprocess.Popen

            def start(argv, **more):  # only the one of lane1 breaks
                seen.append(argv[3])
                return (broken if argv[3] == 'lane1' else real)(argv, **more)
            with mock.patch.object(subprocess, 'Popen', start):
                watcher.run_pass()
        self.assertEqual(['lane1', 'lane2'], seen)
        self.assertEqual([], self.left_of(programs), 'the program was not waited for')
        self.assertEqual(before, base.open_fds())
        self.assertEqual(['FIRED done lane2'], self.fired(rig.lines))
        self.assertEqual(('2', '2', '1'), self.counts(rig.lines, 'calls', 'launched', 'errors'))


@NEEDS_POSIX
class HelperThreadTests(Case):
    """C-R754-71: the mask is the calling thread's own, so a second thread lets every signal through."""

    def held_back(self):
        """Whether a signal to this process waits while this thread, inside block(), holds it back."""
        with base.stopping(signal.SIGINT):
            before = donewatch.block()
            try:
                os.kill(os.getpid(), signal.SIGINT)
                until = time.monotonic() + 0.5
                while time.monotonic() < until:
                    time.sleep(0.01)
                signal.sigwait([signal.SIGINT])  # it is pending: taken here, so that it does nothing any more
                return True
            except base.Stopped:
                return False
            finally:
                donewatch.unblock(before)

    def own_world(self):
        """A rig for the real program and its real user: a root of this user with one marker, and no lane."""
        user = donewatch._own_user()
        if not user or not donewatch.USER.fullmatch(user):
            self.skipTest('the name of this account is not one the program takes')
        rig = base.Rig(self, users=[user])
        folder = rig.folder(user, 'a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        return rig, ['add', '--user', user, '--dir', folder, '--done', 'DONE-a']

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_with_a_helper_thread_the_mask_holds_nothing_back_so_the_program_does_not_look(self):
        self.assertTrue(self.held_back(), 'with one thread the mask holds')
        with helper_thread():
            self.assertFalse(self.held_back(), 'the other thread took the signal, and its handler ran in this one')
        self.assertTrue(self.held_back())
        rig, add = self.own_world()
        with helper_thread(), base.recorded_forks() as pids:
            code, said = rig.main(*add)
        self.assertEqual((3, 0), (code, len(pids)), said)
        self.assertIn('could not be looked at', said)
        self.assertEqual(0, rig.main(*add)[0])
        with helper_thread(), base.recorded_forks() as pids:
            code, said = rig.main('run', '--once')
        lines = said.splitlines()
        self.assertEqual((0, 0, []), (code, len(pids), self.fired(lines)), said)
        self.assertEqual(('1', '0', '0', '1'), self.counts(lines, 'watches', 'fired', 'refused', 'errors'))
        self.assertEqual(1, len([l for l in lines if ' LOOK-FAILED ' in l and 'more than one thread' in l]), said)
        code, said = rig.main('run', '--once')  # nothing was dropped, and with one thread it looks again
        self.assertEqual((0, 1, '0'), (code, len(self.fired(said.splitlines())),
                                       self.counts(said.splitlines(), 'errors')[0]), said)

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_a_thread_that_python_does_not_know_counts_too(self):
        """As one that a C library starts: it is in no list of the threading module."""
        import _thread
        rig, add = self.own_world()
        self.assertEqual(0, rig.main(*add)[0])
        lock = _thread.allocate_lock()
        lock.acquire()
        _thread.start_new_thread(lock.acquire, ())
        try:
            self.assertEqual(1, threading.active_count())
            code, said = rig.main('run', '--once')
        finally:
            lock.release()
        self.assertEqual((0, [], '1'), (code, self.fired(said.splitlines()),
                                        self.counts(said.splitlines(), 'errors')[0]), said)

    @in_fresh_interpreter
    def test_where_the_system_lists_no_threads_those_of_python_count(self):
        self.assertTrue(hasattr(donewatch, 'check_alone'), 'the threads are not looked at')
        with mock.patch.object(donewatch, 'THREADS', '/proc/there-is-no-such-list'):
            self.assertIsNone(base.raised(donewatch.check_alone))
            with helper_thread():
                self.assertIs(donewatch.NotLaunched, base.raised(donewatch.check_alone))

    @in_fresh_interpreter
    def test_with_a_helper_thread_a_call_that_needs_the_mask_is_not_made(self):
        argv = ['/bin/echo', 'x', '--']
        for how, sigchld in SIGCHLD.items():
            with self.subTest(sigchld=how), sigchld(), helper_thread(), recorded_programs() as programs:
                answers = []
                stopped = base.raised(lambda: answers.append(donewatch.Runner()(argv, 5)))
                if how == 'ignored':  # its exit status is lost unless SIGCHLD is changed, and that needs the mask
                    self.assertEqual((donewatch.NotLaunched, [], 0), (stopped, answers, len(programs)))
                else:  # as before: a lane user's call goes on where nothing can be held back
                    self.assertEqual((None, [(0, b'x --\n')], 1), (stopped, answers, len(programs)))


@NEEDS_POSIX
class DiagnosisTests(Case):
    """C-R754-65: what broke in this program itself is said, in one short line."""

    TEXT = 'a secret\n\x1b[31m' + 'x' * 5000

    def own(self, **more):
        rig = base.Rig(self, users=['lane1', 'lane2'])
        watcher = rig.watcher(own_user='lane1', **more)
        folder = rig.folder('lane1', 'a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        return rig, watcher, folder

    def check_line(self, rig, user, what):
        found = [line for line in rig.lines if ' LOOK-FAILED ' in line]
        self.assertEqual(1, len(found), rig.lines)
        self.assertRegex(found[0], r'\A[0-9TZ:-]{20} donewatch LOOK-FAILED user=%s %s\Z' % (user, what))
        self.assertLess(len(found[0]), 200)
        self.assertNotIn('secret', found[0])
        self.assertIn(found[0], rig.log_lines())
        self.assertEqual('1', self.counts(rig.lines, 'errors')[0])

    @NEEDS_PROC
    def test_an_error_in_this_process_during_the_look_is_said_in_one_bounded_line(self):
        place = r' at [a-z_]+:[0-9]+'
        cases = {'a RuntimeError': (RuntimeError(self.TEXT), 'RuntimeError' + place),
                 'an OSError': (OSError(errno.EMFILE, self.TEXT), 'OSError EMFILE' + place),
                 'an OSError with no number': (OSError(self.TEXT), 'OSError' + place),
                 'a very long name': (type('X' * 5000, (Exception,), {})(), r'X{40}\.\.\.' + place)}
        for name, (error, what) in cases.items():
            with self.subTest(name=name):
                rig, watcher, folder = self.own()
                watcher.add('lane1', folder, 'DONE-a')
                with mock.patch.object(donewatch.Runner, 'collect', staticmethod(mock.Mock(side_effect=error))):
                    watcher.run_pass()
                self.check_line(rig, 'lane1', what)
                self.assertEqual([], self.fired(rig.lines))
                del rig.lines[:]
                watcher.run_pass()  # it is not said again when the next look is good
                self.assertEqual((1, 2), (len(self.fired(rig.lines)), len(rig.lines)), rig.lines)

    @NEEDS_PROC
    def test_add_says_what_broke(self):
        rig, watcher, folder = self.own()
        with mock.patch.object(donewatch.Runner, 'collect', staticmethod(mock.Mock(side_effect=RuntimeError(self.TEXT)))):
            with self.assertRaisesRegex(donewatch.Refused, r'could not be looked at .*RuntimeError at [a-z_]+:[0-9]+') as seen:
                watcher.add('lane1', folder, 'DONE-a')
        self.assertNotIn('secret', str(seen.exception))

    def test_an_error_in_this_process_during_a_call_is_said_too(self):
        rig, watcher, _ = self.own(runner=mock.Mock(side_effect=OSError(errno.ENOMEM, self.TEXT)))
        watcher.add('lane2', rig.folder('lane2', 'a'), 'DONE-a')
        watcher.run_pass()
        self.check_line(rig, 'lane2', 'OSError ENOMEM at [a-z_]+:[0-9]+')

    def test_a_call_that_cannot_be_started_says_why(self):
        """No process is no evidence, and errors= alone does not say that this program had no descriptor left."""
        cases = {'no descriptor': (OSError(errno.EMFILE, self.TEXT), 'OSError EMFILE at launch:[0-9]+'),
                 'no process': (BlockingIOError(errno.EAGAIN, self.TEXT), 'BlockingIOError EAGAIN at launch:[0-9]+'),
                 'no program': (None, 'FileNotFoundError ENOENT at launch:[0-9]+')}
        for name, (error, what) in cases.items():
            with self.subTest(name=name):
                rig, watcher, _ = self.own()
                watcher.add('lane2', rig.folder('lane2', 'a'), 'DONE-a')
                if error is None:
                    rig.sudo.unlink()
                    watcher.run_pass()
                else:
                    with mock.patch.object(subprocess, 'Popen', side_effect=error):
                        watcher.run_pass()
                self.check_line(rig, 'lane2', what)
                self.assertEqual(('1', '0', '0'), self.counts(rig.lines, 'calls', 'launched', 'sudo'))

    @in_fresh_interpreter
    def test_a_call_that_is_not_made_beside_a_second_thread_says_why(self):
        rig, watcher, _ = self.own()
        watcher.add('lane2', rig.folder('lane2', 'a'), 'DONE-a')
        with base.ignored_sigchld(), helper_thread():
            watcher.run_pass()
        self.check_line(rig, 'lane2', 'this process has more than one thread, so the signals cannot be held back')

    def test_a_call_that_waits_for_the_last_one_is_only_counted(self):
        """Nothing broke in this program: the last call still hangs, and the pass line shows calls > launched."""
        rig, watcher, _ = self.own(runner=mock.Mock(side_effect=donewatch.NotLaunched))
        watcher.add('lane2', rig.folder('lane2', 'a'), 'DONE-a')
        watcher.run_pass()
        self.assertEqual(('0', '1'), self.counts(rig.lines, 'launched', 'errors'))
        self.assertEqual(1, len(rig.lines), rig.lines)

    def test_an_error_nobody_expected_at_the_start_of_a_call_does_not_stop_the_pass(self):
        rig = base.Rig(self, users=['lane1', 'lane2'])
        watcher, real, broken = rig.watcher(), subprocess.Popen, []
        for user in ('lane1', 'lane2'):
            folder = rig.folder(user, 'a')
            rig.touch(os.path.join(folder, 'DONE-a'))
            watcher.add(user, folder, 'DONE-a')

        def start(*args, **more):
            if not broken:
                broken.append(1)
                raise MemoryError(self.TEXT)
            return real(*args, **more)
        with mock.patch.object(subprocess, 'Popen', start):
            self.assertIsNone(base.raised(watcher.run_pass))
        self.check_line(rig, 'lane1', 'MemoryError at launch:[0-9]+')
        self.assertEqual(['FIRED done lane2'], self.fired(rig.lines))

    def test_a_text_of_this_program_is_cut_too(self):
        self.assertTrue(hasattr(donewatch, 'diagnosis'), 'nothing says what broke')
        self.assertEqual('x' * 100 + '...', donewatch.diagnosis(donewatch.Unsure('x' * 5000)))

    def test_an_error_nobody_expected_in_a_call_does_not_stop_the_pass(self):
        rig = base.Rig(self, users=['lane1', 'lane2'])
        watcher, real, broken = rig.watcher(), donewatch.Runner.collect, []
        for user in ('lane1', 'lane2'):
            folder = rig.folder(user, 'a')
            rig.touch(os.path.join(folder, 'DONE-a'))
            watcher.add(user, folder, 'DONE-a')

        def collect(*args):
            if not broken:
                broken.append(1)
                raise RuntimeError(self.TEXT)
            return real(*args)
        with mock.patch.object(donewatch.Runner, 'collect', staticmethod(collect)):
            self.assertIsNone(base.raised(watcher.run_pass))
        self.check_line(rig, 'lane1', 'RuntimeError at [a-z_]+:[0-9]+')
        self.assertEqual(['FIRED done lane2'], self.fired(rig.lines))

    def test_an_error_nobody_expected_ends_the_program_with_one_bounded_line(self):
        rig = base.Rig(self)
        code = '''if True:
            import runpy, secrets, sys
            def broken(*_):
                raise RuntimeError('a secret' + chr(10) + 'x' * 5000)
            secrets.token_hex = broken
            program, sys.argv = sys.argv[1], sys.argv[1:]
            runpy.run_path(program, run_name='__main__')
        '''
        ended, said = run_python(rig.base, [
            '-c', code, str(base.PROGRAM), '--config', str(rig.config_path), 'add', '--user', 'lane1',
            '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a'], limit=60)
        self.assertEqual(1, len(said.splitlines()), said[:2000])
        self.assertRegex(said, r'\Adonewatch: stopped by an unexpected error: RuntimeError at add:[0-9]+\n\Z')
        self.assertEqual(1, ended)
        self.assertEqual(b'', rig.state_bytes())


@NEEDS_POSIX
class SelectorTests(Case):
    """The selector that main no longer uses was a descriptor of its own, which an interrupt could leave open."""

    def test_a_wait_has_no_descriptor_of_its_own_and_leaves_none_after_an_interrupt(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        with no_collection(), os.fdopen(reader, 'rb') as stream:
            before, during = base.open_fds(), []

            def check():
                during.append(sorted(base.open_fds() - before))
                raise base.Stopped
            stopped = base.raised(lambda: donewatch.Runner.collect(stream, time.monotonic() + 5, check))
            left = self.closed(base.open_fds() - before)
        self.assertEqual((base.Stopped, [[]], []), (stopped, during, left))

    @in_fresh_interpreter
    def test_an_interrupt_at_any_line_of_a_wait_leaves_no_descriptor(self):
        sweep = base.Sweep(donewatch.guarded.__code__.co_filename, selectors.__file__)
        while True:
            reader, writer = os.pipe()
            os.write(writer, b'x\n')
            os.close(writer)
            with no_collection(), os.fdopen(reader, 'rb') as stream, base.stopping(signal.SIGINT):
                before = base.open_fds()
                stopped = base.raised(lambda: sweep.run(lambda: donewatch.Runner.collect(stream, time.monotonic() + 5)))
                left = self.closed(base.open_fds() - before)
            if not sweep.at:
                break
            self.assertEqual((base.Stopped, []), (stopped, left), sweep.at)
        self.assertIsNone(stopped)
        self.assertGreater(len(sweep.places), 20)


@NEEDS_POSIX
class FixtureTests(Case):
    """C-R754-67: a system without /proc has no look of the own user, so its success tests are skipped there."""

    #: Loaded by an interpreter at its start: it then finds no /proc, and neither does any interpreter it starts.
    HIDDEN = '''
import errno, os
class Hidden:  # not a function: one that is stored in a class would become a method
    def __init__(self, real):
        self.real = real
    def __call__(self, path='.', *args, **more):
        if isinstance(path, str) and path.startswith('/proc/'):
            raise FileNotFoundError(errno.ENOENT, 'no /proc', path)
        return self.real(path, *args, **more)
for name in ('listdir', 'stat', 'readlink'):
    setattr(os, name, Hidden(getattr(os, name)))
'''

    @NEEDS_PROC
    def test_without_proc_the_tests_of_the_watch_are_skipped_and_none_fails(self):
        folder = Path(tempfile.mkdtemp(prefix='dw'))
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / 'sitecustomize.py').write_text(self.HIDDEN, encoding='utf-8')
        ended, said = run_python(folder, ['-m', 'unittest', '-v', 'tests.test_donewatch'], path=[folder])
        failed = sorted(set(re.findall(r'^(?:FAIL|ERROR): (\w+)', said, re.MULTILINE)))
        self.assertEqual([], failed, '%d tests need /proc and do not say so' % len(failed))
        self.assertEqual(0, ended, said[-2000:])
        skipped = re.findall(r"^(\w+) \(.*skipped '([^']*)'", said, re.MULTILINE)
        self.assertGreater(len([name for name, why in skipped if '/proc' in why]), 30, said[-2000:])
        self.assertGreater(len(re.findall(r' \.\.\. ok$', said, re.MULTILINE)), 100, 'far more was skipped than needs /proc')


if __name__ == '__main__':
    unittest.main()
