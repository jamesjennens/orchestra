"""The DONE watch, hardened further (kittrial-htp8, round 2): the findings R-HTP8-01 to -04 of the outside review.

A mask that is lost ends the program, an error after the start is not a refusal to start, an error before a program is
started concerns one lane only, and no Ctrl-C is swallowed. The fixtures are those of test_donewatch.py. A test that
needs the mask runs in an interpreter of its own, because a process with a second thread has none.
"""
import contextlib
import errno
import functools
import io
import json
import os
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
import test_donewatch as base  # the modules, not their names: their test classes must not run here once more
import test_donewatch_hardening as first

donewatch, NEEDS_POSIX, NEEDS_PROC = base.donewatch, base.NEEDS_POSIX, base.NEEDS_PROC
ALONE = False  # True only in an interpreter that runs alone()
UNEXPECTED = r'\Adonewatch: stopped by an unexpected error: %s at [a-z_]+:[0-9]+\n\Z'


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


def in_fresh_interpreter(test):
    """As the decorator of the same name in test_donewatch.py, for the tests of this module."""
    @functools.wraps(test)
    def outside(self):
        if ALONE:
            return test(self)
        folder = Path(tempfile.mkdtemp(prefix='dw'))
        self.addCleanup(shutil.rmtree, folder, True)
        report = folder / 'report.json'
        ended, said = first.run_python(folder, [
            '-c', 'import sys, test_donewatch_hardening_r2 as t; t.alone(*sys.argv[1:])',
            '%s.%s' % (type(self).__name__, test.__name__), str(report)])
        self.assertTrue(report.exists(), 'no report from the interpreter (%s): %s' % (ended, said))
        found = json.loads(report.read_text(encoding='utf-8'))
        for case, trace in found.pop('failed'):
            with self.subTest(alone=case):
                self.fail(trace)
        self.assertEqual(({'threads': 1, 'ran': 1, 'skipped': 0}, 0), (found, ended), said)
    return outside


class Slept(BaseException):
    """The program went to sleep until its next pass."""


@contextlib.contextmanager
def sleeping(then):
    """``then()`` in the place of the sleep between two passes. The short sleeps of a wait are real."""
    real = time.sleep

    def sleep(seconds):
        return then() if seconds >= donewatch.INTERVAL_FLOOR else real(seconds)
    with mock.patch.object(time, 'sleep', sleep):
        yield


def slept():
    raise Slept


@contextlib.contextmanager
def broken_mask(block=(), restore=(), ctrl_c=False):
    """In this process the calls with these numbers fail: those that block signals, and those that put a mask back.

    With ``ctrl_c`` an interrupt is raised out of the first call that blocks signals, when it has blocked them. The mask
    is put right in the end.
    """
    real, me, count = signal.pthread_sigmask, os.getpid(), {signal.SIG_BLOCK: 0, signal.SIG_SETMASK: 0}
    failing = {signal.SIG_BLOCK: block, signal.SIG_SETMASK: restore}

    def masking(how, signals):
        if os.getpid() != me or how == signal.SIG_BLOCK and not signals:  # a child, or a mere question
            return real(how, signals)
        count[how] += 1
        if count[how] in failing[how]:
            raise ValueError
        answer = real(how, signals)
        if ctrl_c and how == signal.SIG_BLOCK and count[how] == 1:
            raise KeyboardInterrupt
        return answer
    mask = base.blocked()
    try:
        with mock.patch.object(signal, 'pthread_sigmask', masking):
            yield
    finally:
        real(signal.SIG_SETMASK, mask)


@contextlib.contextmanager
def started_lanes(error=None):
    """The lane users for whom a program was to be started; the first start fails with ``error``, if there is one."""
    real, users = subprocess.Popen, []

    def start(argv, **more):
        users.append(argv[3])
        if error and len(users) == 1:
            raise error
        return real(argv, **more)
    with mock.patch.object(subprocess, 'Popen', start):
        yield users


def raised(action):
    """The name of what ``action`` raises: MaskLost is not there before the change."""
    found = base.raised(action)
    return found and found.__name__


class Case(unittest.TestCase):
    def setUp(self):
        base.needs_program(self)

    def lanes(self, users=('lane1', 'lane2'), **more):
        """A rig and a watcher in which every user has one watch, and its marker is there."""
        rig = base.Rig(self, users=users)
        rig.now[0] = time.time()  # program() goes by the real clock, and must not take these watches for later ones
        watcher = rig.watcher(**more)
        for user in users:
            folder = rig.folder(user, 'a')
            rig.touch(os.path.join(folder, 'DONE-a'))
            watcher.add(user, folder, 'DONE-a')
        return rig, watcher

    def program(self, rig, *arguments, **more):
        """``(exit code, stdout, stderr)`` of the whole program. What gets past it is told in place of the code."""
        out, err = io.StringIO(), io.StringIO()
        watcher = functools.partial(donewatch.Watcher, runner=rig.runner(), **more)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(donewatch, 'Watcher', watcher), \
                mock.patch.object(sys, 'argv', ['donewatch.py', '--config', str(rig.config_path)] + list(arguments)):
            try:
                code = donewatch.program()
            except BaseException as error:
                code = 'ended by %s' % type(error).__name__
        return code, out.getvalue(), err.getvalue()

    def fired(self, text):
        return [' '.join(line.split()[2:5]) for line in text.splitlines() if ' FIRED ' in line]

    def counts(self, text, *names):
        return tuple(base.field(base.last_pass(text.splitlines()), name) for name in names)

    def is_running(self, watcher):
        """Whether somebody holds the lock of ``run``."""
        try:
            with watcher.run_lock():
                return False
        except donewatch.Refused:
            return True


@NEEDS_POSIX
class LostMaskTests(Case):
    """R-HTP8-01: signals that cannot be let through again end the program, before anything else is started."""

    def check_the_end(self, rig, watcher, ended, watches):
        code, out, err = ended
        self.assertEqual(1, code, (out, err))
        self.assertRegex(err, UNEXPECTED % 'MaskLost')
        self.assertEqual(('', []), (out, rig.log_lines()))
        self.assertEqual(watches, [w['user'] for w in watcher.watches()])
        self.assertFalse(self.is_running(watcher))

    @in_fresh_interpreter
    def test_after_a_call_the_other_lane_is_not_called_and_the_program_ends(self):
        """No second program can then be born with the signals blocked, and no sleep can be deaf to Ctrl-C."""
        for how, sigchld in first.SIGCHLD.items():
            for error in (None, OSError(errno.EMFILE, 'x')):  # a call that is answered, and one that is not started
                with self.subTest(sigchld=how, error=error):
                    rig, watcher = self.lanes()
                    with sigchld(), sleeping(slept), started_lanes(error) as users, broken_mask(restore=(1, 2)):
                        ended = self.program(rig, 'run')
                        self.assertEqual(set(donewatch.interrupts()), base.blocked(), 'the mask was not lost')
                    self.assertEqual(['lane1'], users)
                    self.check_the_end(rig, watcher, ended, ['lane1', 'lane2'])

    @in_fresh_interpreter
    def test_before_a_call_nothing_is_started_and_the_program_ends(self):
        for how, sigchld in first.SIGCHLD.items():
            with self.subTest(sigchld=how):
                rig, watcher = self.lanes()
                with sigchld(), sleeping(slept), started_lanes() as users, broken_mask(block=(1,), restore=(1, 2)):
                    ended = self.program(rig, 'run')
                self.assertEqual([], users)
                self.check_the_end(rig, watcher, ended, ['lane1', 'lane2'])

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_after_a_look_the_program_ends_too(self):
        rig, watcher = self.lanes(users=['lane1'], own_user='lane1')
        with sleeping(slept), broken_mask(restore=(1, 2)):
            ended = self.program(rig, 'run', own_user='lane1')
        self.check_the_end(rig, watcher, ended, ['lane1'])
        with broken_mask(restore=(1, 2)):
            ended = self.program(rig, 'add', '--user', 'lane1', '--dir', rig.folder('lane1', 'b'), '--done', 'DONE-b',
                                 own_user='lane1')
        self.check_the_end(rig, watcher, ended, ['lane1'])

    @in_fresh_interpreter
    def test_a_single_failure_is_one_error_and_the_run_goes_on(self):
        rig, watcher = self.lanes()
        with sleeping(slept), started_lanes() as users, broken_mask(restore=(1,)):
            code, out, err = self.program(rig, 'run')
            self.assertEqual(set(), base.blocked())
        self.assertEqual(('ended by Slept', ''), (code, err), 'it did not get to its sleep')
        self.assertEqual((['lane1', 'lane2'], ['FIRED done lane2']), (users, self.fired(out)))
        self.assertEqual(('2', '2', '2', '1'), self.counts(out, 'calls', 'launched', 'sudo', 'errors'))

    @in_fresh_interpreter
    def test_which_error_is_raised_when_the_mask_is_lost(self):
        """It goes before an ordinary error and before an interrupt that is only announced, for that one stays blocked
        now. One that was delivered goes before it, whichever of the two came first.
        """
        def fail(error):
            def step(*_):
                if error:
                    raise error
            return step
        for error, expected in ((None, 'MaskLost'), (OSError(errno.EMFILE, 'x'), 'MaskLost'),
                                (donewatch.NotLaunched('x'), 'MaskLost'), (donewatch.Interrupted(), 'MaskLost'),
                                (KeyboardInterrupt(), 'KeyboardInterrupt'), (base.Stopped(), 'Stopped')):
            for name, steps in (('the start', (fail(error), fail(None))), ('the body', (fail(None), fail(error))),
                                ('the cleanup', (fail(None), fail(None), fail(error)))):
                with self.subTest(error=error, at=name), broken_mask(restore=(1, 2)):
                    self.assertEqual(expected, raised(lambda: donewatch.guarded(*steps)))
        with self.subTest('lost first'), broken_mask(block=(2,), restore=(1, 2)):
            self.assertEqual('KeyboardInterrupt', raised(
                lambda: donewatch.guarded(fail(None), fail(None), fail(KeyboardInterrupt()))))


@NEEDS_POSIX
class CtrlCTests(Case):
    """R-HTP8-04: a Ctrl-C that arrives as the signals are being blocked is raised, whatever the undoing does."""

    @in_fresh_interpreter
    def test_it_is_not_swallowed_and_nothing_is_done(self):
        for restore in ((), (1,), (1, 2)):
            for needed in (True, False):
                with self.subTest(restore=restore, needed=needed), broken_mask(restore=restore, ctrl_c=True):
                    done = []
                    self.assertEqual(('KeyboardInterrupt', []), (raised(lambda: donewatch.guarded(
                        lambda: done.append('start'), lambda _: done.append('body'), needed=needed)), done))
                    if len(restore) < 2:
                        self.assertEqual(set(), base.blocked())

    @in_fresh_interpreter
    def test_it_ends_the_program_before_a_call_is_made(self):
        rig, watcher = self.lanes()
        with sleeping(slept), started_lanes() as users, broken_mask(restore=(1,), ctrl_c=True):
            code, out, _ = self.program(rig, 'run')
        self.assertEqual(('ended by KeyboardInterrupt', '', []), (code, out, users))
        self.assertEqual(2, len(watcher.watches()))


@NEEDS_POSIX
class BeforeTheStartTests(Case):
    """R-HTP8-03: what breaks before a program is started is no launched call, and concerns no other lane."""

    def check_the_pass(self, rig, watcher, what, launched):
        """One pass, in which something breaks for lane1: ``what`` is its line, and lane2 fires."""
        del rig.lines[:]
        with started_lanes() as users:
            self.assertIsNone(raised(watcher.run_pass), 'the pass was stopped')
        text = '\n'.join(rig.lines)
        found = [line for line in rig.lines if ' LOOK-FAILED ' in line]
        self.assertEqual(1, len(found), rig.lines)
        self.assertRegex(found[0], r' LOOK-FAILED user=lane1 %s\Z' % what)
        self.assertIn(found[0], rig.log_lines())
        self.assertEqual((['FIRED done lane2'], ('2', launched, launched, '1')),
                         (self.fired(text), self.counts(text, 'calls', 'launched', 'sudo', 'errors')))
        self.assertEqual(['lane1'], [w['user'] for w in watcher.watches()])
        return users

    def runner(self, rig):
        """``(what a Watcher takes, the Runner in it)``: with the fake sudo, as in the rig."""
        real = donewatch.Runner()
        return (lambda argv, timeout: real([str(rig.sudo)] + argv[1:], timeout)), real

    def test_a_program_that_cannot_be_polled_stays_the_only_one(self):
        class Program:
            answers = None

            def poll(self):
                if isinstance(self.answers, Exception):
                    raise self.answers
                return self.answers
        for error, what in ((RuntimeError('secret'), 'RuntimeError at [a-z_]+:[0-9]+'),
                            (OSError(errno.EINVAL, 'secret'), 'OSError EINVAL at [a-z_]+:[0-9]+')):
            with self.subTest(error=error):
                rig, watcher = self.lanes()
                watcher.runner, runner = self.runner(rig)
                key, program = (str(rig.sudo), '-n', '-u', 'lane1'), Program()
                runner.left[key], program.answers = program, error
                self.assertEqual(['lane2'], self.check_the_pass(rig, watcher, what, '1'))
                self.assertEqual({key: program}, runner.left)
                program.answers = None  # it can be polled again, and it still runs
                with started_lanes() as users:
                    watcher.run_pass()
                self.assertEqual(([], {key: program}), (users, runner.left))
                program.answers = 0  # now it has gone
                with started_lanes() as users:
                    watcher.run_pass()
                self.assertEqual((['lane1'], {}, []), (users, runner.left, watcher.watches()))

    @in_fresh_interpreter
    def test_an_error_at_any_step_before_the_start_is_not_launched(self):
        """It is not the poll alone: the look at SIGCHLD, the count of the threads and the change of SIGCHLD too."""
        real = {name: getattr(donewatch, name) for name in ('sigchld_ignored', 'check_alone', 'set_sigchld')}
        for name, sigchld in (('sigchld_ignored', first.usual_sigchld), ('check_alone', first.usual_sigchld),
                              ('set_sigchld', base.ignored_sigchld)):
            with self.subTest(step=name):
                rig, watcher = self.lanes()
                broken = []

                def step(*args):
                    if not broken:
                        broken.append(1)
                        raise RuntimeError('secret')
                    return real[name](*args)
                with sigchld(), mock.patch.object(donewatch, name, step):
                    users = self.check_the_pass(rig, watcher, 'RuntimeError at [a-z_]+:[0-9]+', '1')
                self.assertEqual((['lane2'], [1]), (users, broken))

    def test_an_error_when_a_program_may_have_been_started_is_still_a_launched_call(self):
        rig, watcher = self.lanes()
        real = subprocess.Popen

        def start(argv, **more):
            if argv[3] == 'lane1':
                raise MemoryError
            return real(argv, **more)
        with mock.patch.object(subprocess, 'Popen', start):
            self.check_the_pass(rig, watcher, 'MemoryError at launch:[0-9]+', '2')


@NEEDS_POSIX
class AfterTheStartTests(Case):
    """R-HTP8-02: only what is wrong before the start is a refusal to start."""

    def test_a_missing_file_while_it_runs_is_an_unexpected_error(self):
        for arguments in (['run', '--once'], ['run']):
            with self.subTest(arguments=arguments):
                rig, watcher = self.lanes(users=['lane1'])
                missing = FileNotFoundError(errno.ENOENT, 'secret')
                with sleeping(slept), mock.patch.object(donewatch.Watcher, 'save_state', side_effect=missing):
                    code, out, err = self.program(rig, *arguments)
                self.assertEqual((1, ['FIRED done lane1']), (code, self.fired(out)), err)
                self.assertRegex(err, UNEXPECTED % 'FileNotFoundError ENOENT')
                self.assertEqual(1, len(watcher.watches()))
                self.assertFalse(self.is_running(watcher))

    def test_a_refusal_out_of_a_pass_is_an_unexpected_error_and_the_lock_is_held_until_then(self):
        rig, watcher = self.lanes()
        real, passes, sleeps = donewatch.Watcher.run_pass, [], []

        def run_pass(watching):
            passes.append(self.is_running(watcher))
            if len(passes) == 2:
                raise donewatch.Refused('secret')
            return real(watching)
        with sleeping(lambda: sleeps.append(self.is_running(watcher))), \
                mock.patch.object(donewatch.Watcher, 'run_pass', run_pass):
            code, out, err = self.program(rig, 'run')
        self.assertEqual((1, ['FIRED done lane1', 'FIRED done lane2']), (code, self.fired(out)), err)
        self.assertRegex(err, UNEXPECTED % 'Refused')
        self.assertEqual(([True, True], [True]), (passes, sleeps), 'the lock was not held')
        self.assertFalse(self.is_running(watcher), 'the lock is still held')

    def test_what_is_wrong_at_the_start_is_still_refused(self):
        def missing(rig, _):
            rig.config_path.unlink()
            return contextlib.nullcontext()

        def damaged(rig, _):
            rig.damage_state('{')
            return contextlib.nullcontext()

        def running(_, watcher):
            return watcher.run_lock()
        for wrong, arguments, reason in (
                (missing, ['run', '--once'], 'the config file cannot be read'),
                (missing, ['run'], 'the config file cannot be read'),
                (missing, ['list'], 'the config file cannot be read'),
                (damaged, ['run', '--once'], 'the state file is not valid JSON'),
                (running, ['run', '--once'], 'a donewatch run is already running'),
                (lambda *_: contextlib.nullcontext(), ['run', '--interval', '86401'],
                 'the interval must be at most 86400 seconds')):
            with self.subTest(wrong=wrong.__name__, arguments=arguments):
                rig, watcher = self.lanes(users=['lane1'])
                with sleeping(slept), wrong(rig, watcher), started_lanes() as users:
                    ended = self.program(rig, *arguments)
                self.assertEqual((2, '', 'donewatch: refused to start: %s\n' % reason), ended)
                self.assertEqual([], users)


if __name__ == '__main__':
    unittest.main()
