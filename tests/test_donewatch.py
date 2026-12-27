"""The DONE watch (kittrial-5bb.754): tools/donewatch/donewatch.py.

It watches lane DONE and BLOCKED markers in other users' folders with ONE privileged call per lane user per
pass (``sudo -n -u USER -- stat --printf ... -- paths``), prunes what fired, went stale or was refused, refuses to
grow past its caps with a sentence, writes one line per pass to a bounded log, never builds a shell, never follows
a symbolic link and never opens a marker.

Every test runs on temporary trees with a FAKE counting sudo (a script that records each call and runs the rest of
its arguments as the calling user) and the real ``stat``. The fake takes the place of /usr/bin/sudo through the
Watcher's ``runner`` argument, which the CLI never sets. No real sudo and no lane folder is ever touched.
"""
import ast
import builtins
import contextlib
import copy
import errno
import functools
import gc
import inspect
import io
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
PROGRAM = KIT / 'tools' / 'donewatch' / 'donewatch.py'
sys.path.insert(0, str(KIT / 'tools' / 'donewatch'))
try:
    import donewatch
except ImportError:  # the unchanged base has no program: every test then FAILS on the assertion below
    donewatch = None

POSIX_ONLY = {'fcntl', 'pwd', 'grp', 'termios', 'tty', 'pty', 'resource', 'curses', 'readline', 'posix', 'syslog'}
SUDO, STAT = '/usr/bin/sudo', '/usr/bin/stat'
#: For a class whose tests build a Rig and run the program in it. What must hold on every system is in PlatformTests.
NEEDS_POSIX = unittest.skipUnless(os.name == 'posix', 'needs POSIX: sh, stat, getuid, fcntl, modes, links')
#: For a test in which the own user's look must succeed: its child lists its descriptors there, or it does not look.
NEEDS_PROC = unittest.skipUnless(os.path.isdir('/proc/self/fd'), 'the look of the own user needs /proc')
HOUR = 3600
T0 = 1_800_000_000.0


def needs_program(test):
    test.assertIsNotNone(donewatch, 'tools/donewatch/donewatch.py is absent')


ALONE = False  # True only in an interpreter that runs alone()
ALONE_LIMIT = 300  # seconds for one test there; it takes a few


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
    """For a test that sends a signal inside a masked step: it runs in an interpreter of its own, and fails here.

    The mask is the calling thread's, and donewatch has only that one. The whole suite's process has more: there the
    system gives the signal to another thread, and Python then runs its handler in the main one, masked or not.
    """
    @functools.wraps(test)
    def outside(self):
        if ALONE:
            return test(self)
        folder = Path(tempfile.mkdtemp(prefix='dw'))
        self.addCleanup(shutil.rmtree, folder, True)
        report, name = folder / 'report.json', '%s.%s' % (type(self).__name__, test.__name__)
        # The caller's own path comes last: tools/clock_shift_run.py reaches this interpreter through it.
        path = [str(KIT), str(KIT / 'tests')] + [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]
        code = 'import sys, test_donewatch; test_donewatch.alone(*sys.argv[1:])'
        with open(folder / 'output', 'w+b') as output:  # not a pipe: a child that is left over would hold it open
            try:
                ended = subprocess.run([sys.executable, '-B', '-c', code, name, str(report)], cwd=str(KIT),
                                       env=dict(os.environ, PYTHONPATH=os.pathsep.join(path)), timeout=ALONE_LIMIT,
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT).returncode
            except subprocess.TimeoutExpired:
                ended = 'stopped at the limit'
            output.seek(0)
            said = output.read().decode('utf-8', 'replace')
        self.assertTrue(report.exists(), 'no report from the interpreter (%s): %s' % (ended, said))
        found = json.loads(report.read_text(encoding='utf-8'))
        for case, trace in found.pop('failed'):
            with self.subTest(alone=case):
                self.fail(trace)
        self.assertEqual(({'threads': 1, 'ran': 1, 'skipped': 0}, 0), (found, ended), said)
    return outside


class Rig:
    """A temporary world: lane roots, a config directory, a fake counting sudo, a fake clock."""

    def __init__(self, test, users=('lane1',), limits=None, sudo_body=None, extra=None):
        self.test = test
        self.base = Path(tempfile.mkdtemp(prefix='dw'))
        test.addCleanup(shutil.rmtree, self.base, True)
        self.home = self.base / 'pm'
        self.home.mkdir(mode=0o700)
        self.calls = self.base / 'sudo-calls.txt'
        self.sudo = self.base / 'fake-sudo'
        body = sudo_body or (
            '[ "$1" = -n ] && [ "$2" = -u ] && [ "$4" = -- ] || { echo "fake sudo: bad arguments" >&2; exit 97; }\n'
            'echo "call $3" >> %s\nshift 4\nexec "$@"\n' % self.calls)
        self.sudo.write_text('#!/bin/sh\n' + body, encoding='utf-8')
        self.sudo.chmod(0o700)
        self.roots = {}
        for user in users:
            root = self.base / 'lanes' / user / 'work'
            root.mkdir(parents=True)
            self.roots[user] = str(root)
        self.config_path = self.home / 'donewatch.json'
        document = {'users': {u: [r] for u, r in self.roots.items()}}
        if limits:
            document['limits'] = limits
        if extra:
            document.update(extra)
        self.write_config(document)
        self.now = [T0]
        self.lines = []
        self.ran = []

    def runner(self):
        """The program's own bounded runner, with the fake sudo in the place of the real one."""
        real = donewatch.Runner()

        def run(argv, timeout):
            self.ran.append((list(argv), timeout))
            return real([str(self.sudo)] + argv[1:] if argv[0] == SUDO else argv, timeout)
        return run

    def write_config(self, document):
        self.config_path.write_text(json.dumps(document), encoding='utf-8')
        os.chmod(self.config_path, 0o600)

    def watcher(self, own_user='nobody-here', **more):
        more.setdefault('runner', self.runner())
        return donewatch.Watcher(str(self.config_path), clock=lambda: self.now[0], out=self.lines.append,
                                 own_user=own_user, **more)

    def answer(self, records, code=1, ending='\n'):
        """From now on the fake sudo prints these records, whatever it is asked, and exits with ``code``."""
        canned = self.base / 'canned.txt'
        canned.write_text('\n'.join(records) + ending, encoding='utf-8')
        self.sudo.write_text('#!/bin/sh\ncat %s\nexit %d\n' % (canned, code), encoding='utf-8')

    def damage_state(self, text):
        path = self.home / 'donewatch.state.json'
        path.write_text(text, encoding='utf-8')
        os.chmod(path, 0o600)
        return path.read_bytes()

    def folder(self, user, *segments):
        path = Path(self.roots[user], *segments)
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def touch(self, path):
        Path(path).write_text('', encoding='utf-8')

    def sudo_calls(self):
        return self.calls.read_text(encoding='utf-8').splitlines() if self.calls.exists() else []

    def state_bytes(self):
        path = self.home / 'donewatch.state.json'
        return path.read_bytes() if path.exists() else b''

    def log_lines(self):
        path = self.home / 'donewatch.log'
        return path.read_text(encoding='utf-8').splitlines() if path.exists() else []

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        watcher = functools.partial(donewatch.Watcher, runner=self.runner())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(donewatch, 'Watcher', watcher):
            try:
                code = donewatch.main(['--config', str(self.config_path)] + list(args))
            except Exception as error:  # a crash is the failure under test, so it FAILS rather than ERRORs
                raise AssertionError('main %r crashed: %r' % (args[:1], error))
        return code, out.getvalue() + err.getvalue()


def pass_lines(lines):
    return [line for line in lines if ' donewatch pass ' in line]


def last_pass(lines):
    """The newest pass line; a missing one is an assertion failure, never an IndexError."""
    found = pass_lines(lines)
    if not found:
        raise AssertionError('no pass line in %r' % (lines[-3:],))
    return found[-1]


def field(line, name):
    for word in line.split():
        if word.startswith(name + '='):
            return word.split('=', 1)[1]
    raise AssertionError('no %s= in %r' % (name, line))


@NEEDS_POSIX
class PrivilegeTests(unittest.TestCase):
    def setUp(self):
        needs_program(self)

    def test_t1_one_privileged_call_per_lane_user_for_1000_markers(self):
        users = ['lane%d' % n for n in range(1, 9)]
        rig = Rig(self, users=users, limits={'watches': 250, 'markers': 1000, 'users': 8})
        watcher = rig.watcher()
        made = 0
        for n in range(250):
            user = users[n % 8]
            folder = rig.folder(user, 't%d' % n, 'out')
            watcher.add(user, folder, 'DONE-t%d' % n, ['BLOCKED-t%d.md' % n, 'QUESTION-t%d' % n, 'QUESTIONS-t%d.md' % n])
            if n % 10 == 0:
                rig.touch(os.path.join(folder, 'DONE-t%d' % n))
                made += 1
        self.assertEqual(1000, sum(1 + len(w['blocked']) for w in watcher.watches()))
        watcher.run_pass()
        self.assertEqual(8, len(rig.sudo_calls()))
        self.assertEqual(sorted('call ' + u for u in users), sorted(rig.sudo_calls()))
        line = last_pass(rig.lines)
        self.assertEqual(('8', '8', str(made)), (field(line, 'calls'), field(line, 'sudo'), field(line, 'fired')))
        self.assertEqual(made, len([l for l in rig.lines if ' FIRED done ' in l]))
        self.assertEqual(250 - made, len(watcher.watches()))

    def test_t1b_a_user_with_no_watches_gets_no_call(self):
        users = ['lane%d' % n for n in range(1, 9)]
        rig = Rig(self, users=users)
        watcher = rig.watcher()
        for user in users[:3]:
            watcher.add(user, rig.folder(user, 'a', 'out'), 'DONE-a')
        watcher.run_pass()
        self.assertEqual(sorted('call ' + u for u in users[:3]), sorted(rig.sudo_calls()))
        self.assertEqual('3', field(last_pass(rig.lines), 'calls'))

    def test_t1b_no_watches_means_no_calls_and_still_one_pass_line(self):
        rig = Rig(self)
        rig.watcher().run_pass()
        self.assertEqual([], rig.sudo_calls())
        self.assertEqual(1, len(pass_lines(rig.lines)))
        self.assertEqual('0', field(last_pass(rig.lines), 'calls'))

    def test_t1c_the_calls_guard_aborts_a_pass_that_would_make_a_second_call_for_a_user(self):
        rig = Rig(self)
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a', 'out')
        watcher.add('lane1', folder, 'DONE-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        planned = watcher.plan_calls

        def doubled(watches):
            calls = planned(watches)
            return calls + calls
        with mock.patch.object(watcher, 'plan_calls', side_effect=doubled):
            watcher.run_pass()
        self.assertEqual(1, len(rig.sudo_calls()))
        self.assertTrue([l for l in rig.lines if 'donewatch pass ABORTED calls-guard' in l], rig.lines)
        self.assertFalse([l for l in rig.lines if ' FIRED ' in l])
        self.assertEqual(1, len(watcher.watches()))

    def test_t1c_the_calls_guard_refuses_a_second_call_for_one_user_below_the_total(self):
        rig = Rig(self, users=['lane1', 'lane2'])
        watcher = rig.watcher()
        for user in ('lane1', 'lane2'):
            watcher.add(user, rig.folder(user, 'a'), 'DONE-a')
        first, _ = watcher.plan_calls(watcher.watches())
        with mock.patch.object(watcher, 'plan_calls', return_value=[first, first]):
            watcher.run_pass()
        self.assertEqual(['call lane1'], rig.sudo_calls())
        self.assertIn(' ABORTED calls-guard ', last_pass(rig.lines))
        self.assertEqual(2, len(watcher.watches()))

    def test_t1c_the_calls_guard_refuses_a_call_for_a_user_without_watches(self):
        rig = Rig(self, users=['lane1', 'lane2'])
        watcher = rig.watcher()
        watcher.add('lane1', rig.folder('lane1', 'a'), 'DONE-a')
        [first] = watcher.plan_calls(watcher.watches())
        with mock.patch.object(watcher, 'plan_calls', return_value=[first, self.call_for('lane2', first)]):
            watcher.run_pass()
        self.assertEqual(['call lane1'], rig.sudo_calls())
        self.assertIn(' ABORTED calls-guard ', last_pass(rig.lines))

    @staticmethod
    def call_for(user, call):
        other = copy.copy(call)
        other.user, other.argv = user, [SUDO, '-n', '-u', user] + call.argv[4:]
        return other

    def test_t1c_the_calls_guard_refuses_an_unwatched_user_below_the_total(self):
        rig = Rig(self, users=['lane1', 'lane2', 'lane3'])
        watcher = rig.watcher()
        for user in ('lane1', 'lane2'):
            watcher.add(user, rig.folder(user, 'a'), 'DONE-a')
        first = watcher.plan_calls(watcher.watches())[0]
        with mock.patch.object(watcher, 'plan_calls', return_value=[first, self.call_for('lane3', first)]):
            watcher.run_pass()
        self.assertEqual(['call lane1'], rig.sudo_calls())
        self.assertRegex(last_pass(rig.lines), r' ABORTED calls-guard .* user=lane3$')
        self.assertEqual(2, len(watcher.watches()))

    @NEEDS_PROC
    def test_t1c_a_watch_of_the_own_user_makes_no_room_in_the_calls_guard(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                rig = Rig(self, users=['lane1', 'lane2', 'lane3'])
                watcher = rig.watcher(own_user='lane2')
                for user in ('lane1', 'lane2'):
                    watcher.add(user, rig.folder(user, 'a'), 'DONE-a')
                first = watcher.plan_calls(watcher.watches())[0]
                for user in ('lane2', 'lane3'):
                    del rig.lines[:]
                    rig.calls.unlink(missing_ok=True)
                    with mock.patch.object(watcher, 'plan_calls', return_value=[first, self.call_for(user, first)]), \
                            of_another_user(*([rig.roots['lane2']] if foreign else [])):
                        watcher.run_pass()
                    self.assertEqual(['call lane1'], rig.sudo_calls(), user)
                    self.assertRegex(last_pass(rig.lines), r' ABORTED calls-guard .* user=%s$' % user)
                self.assertEqual(2, len(watcher.watches()))

    def test_the_call_is_an_argument_list_with_sudo_n_u_and_stat_without_follow(self):
        rig = Rig(self)
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a', 'out')
        watcher.add('lane1', folder, 'DONE-a', ['BLOCKED-a.md'])
        [call] = watcher.plan_calls(watcher.watches())
        self.assertEqual([SUDO, '-n', '-u', 'lane1', '--', STAT], call.argv[:6])
        self.assertTrue(call.argv[6].startswith('--printf='))
        self.assertEqual('--', call.argv[7])
        self.assertNotIn('-L', call.argv)
        self.assertNotIn('--dereference', call.argv)
        self.assertEqual(rig.roots['lane1'], call.argv[8])
        self.assertIn(os.path.join(folder, 'DONE-a'), call.argv)

    @NEEDS_PROC
    def test_the_programs_own_user_is_looked_at_without_any_call(self):
        rig = Rig(self)
        watcher = rig.watcher(own_user='lane1')
        folder = rig.folder('lane1', 'a', 'out')
        watcher.add('lane1', folder, 'DONE-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        watcher.run_pass()
        self.assertEqual([], rig.ran)
        self.assertEqual(('1', '0', '0', '0', '1', '0'), tuple(
            field(last_pass(rig.lines), n) for n in ('users', 'calls', 'launched', 'sudo', 'fired', 'errors')))


@NEEDS_POSIX
class PruningTests(unittest.TestCase):
    def setUp(self):
        needs_program(self)
        self.rig = Rig(self)
        self.watcher = self.rig.watcher()
        self.folder = self.rig.folder('lane1', 'k1', 'out')

    def test_t2_a_fired_done_is_reported_once_and_pruned(self):
        wid = self.watcher.add('lane1', self.folder, 'DONE-k1', ['BLOCKED-k1.md'])
        self.watcher.run_pass()
        self.assertFalse([l for l in self.rig.lines if ' FIRED ' in l])
        self.rig.touch(os.path.join(self.folder, 'DONE-k1'))
        self.watcher.run_pass()
        fired = [l for l in self.rig.lines if ' FIRED ' in l]
        self.assertEqual(1, len(fired))
        self.assertIn(' FIRED done lane1 %s %s ' % (os.path.join(self.folder, 'DONE-k1'), wid), fired[0] + ' ')
        self.assertEqual([], self.watcher.watches())
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED ' in l]))

    def test_t2_a_blocked_sibling_fires_as_blocked(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ['BLOCKED-k1.md', 'BLOCKED-k1'])
        self.rig.touch(os.path.join(self.folder, 'BLOCKED-k1'))
        self.watcher.run_pass()
        fired = [l for l in self.rig.lines if ' FIRED ' in l]
        self.assertEqual(1, len(fired))
        self.assertIn(' FIRED blocked lane1 %s ' % os.path.join(self.folder, 'BLOCKED-k1'), fired[0])
        self.assertEqual([], self.watcher.watches())

    def test_t2_a_marker_already_there_fires_on_the_first_pass(self):
        self.rig.touch(os.path.join(self.folder, 'DONE-k1'))
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done ' in l]))

    def test_t3_stale_at_the_ttl_by_the_watchers_own_clock(self):
        wid = self.watcher.add('lane1', self.folder, 'DONE-k1', ttl_hours=2)
        self.rig.now[0] = T0 + 2 * HOUR - 1
        self.watcher.run_pass()
        self.assertEqual(1, len(self.watcher.watches()))
        self.rig.now[0] = T0 + 2 * HOUR
        self.watcher.run_pass()
        stale = [l for l in self.rig.lines if ' STALE ' in l]
        self.assertEqual(1, len(stale))
        self.assertIn(' STALE lane1 %s %s' % (self.folder, wid), stale[0])
        self.assertEqual([], self.watcher.watches())
        self.assertEqual('1', field(last_pass(self.rig.lines), 'stale'))

    def test_t3_a_clock_that_goes_back_never_prunes(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ttl_hours=1)
        self.rig.now[0] = T0 - 23 * HOUR
        self.watcher.run_pass()
        self.assertEqual('0', field(last_pass(self.rig.lines), 'stale'))
        self.assertEqual(1, len(self.watcher.watches()))

    def test_t3_a_clock_more_than_a_day_back_stops_the_pass_and_keeps_every_watch(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ttl_hours=1)
        self.rig.touch(os.path.join(self.folder, 'DONE-k1'))
        before = self.rig.state_bytes()
        self.rig.now[0] = T0 - 30 * 24 * HOUR
        self.watcher.run_pass()
        self.assertIn('ABORTED state:', last_pass(self.rig.lines))
        self.assertEqual(before, self.rig.state_bytes())
        self.rig.now[0] = T0
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done ' in l]))

    def test_t3_the_marker_mtime_is_never_the_clock(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ['BLOCKED-k1.md'], ttl_hours=1)
        os.utime(self.folder, (1, 1))  # a mutation that ages a watch by the folder's mtime would prune it
        self.rig.now[0] = T0 + HOUR - 1
        self.watcher.run_pass()
        self.assertEqual(1, len(self.watcher.watches()))

    def test_t3_fired_wins_over_stale_in_the_same_pass(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ttl_hours=1)
        self.rig.touch(os.path.join(self.folder, 'DONE-k1'))
        os.utime(os.path.join(self.folder, 'DONE-k1'), (1, 1))
        self.rig.now[0] = T0 + 5 * HOUR
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done ' in l]))
        self.assertEqual([], [l for l in self.rig.lines if ' STALE ' in l])


@NEEDS_POSIX
class FailedCallTests(unittest.TestCase):
    """T3b: a call that failed is not evidence: nothing fires and nothing is refused on it."""

    def setUp(self):
        needs_program(self)

    def rig_with(self, body, **more):
        rig = Rig(self, sudo_body=body)
        watcher = rig.watcher(**more)
        folder = rig.folder('lane1', 'k1', 'out')
        watcher.add('lane1', folder, 'DONE-k1')
        rig.touch(os.path.join(folder, 'DONE-k1'))
        return rig, watcher, folder

    def check_not_evidence(self, rig, watcher):
        watcher.run_pass()
        self.assertEqual([], [l for l in rig.lines if ' FIRED ' in l or ' REFUSED ' in l])
        self.assertEqual(1, len(watcher.watches()))
        self.assertEqual('1', field(last_pass(rig.lines), 'errors'))

    def test_sudo_refused(self):
        rig, watcher, _ = self.rig_with('echo "sudo: a password is required" >&2\nexit 1\n')
        self.check_not_evidence(rig, watcher)

    def test_a_marker_line_without_the_root_sentinel(self):
        rig, watcher, folder = self.rig_with('exit 1\n')
        # A regular-file line for the marker, but no line for the root: the call did not really happen.
        rig.sudo.write_text('#!/bin/sh\nprintf "81b4 1 %%s\\n" "%s"\nexit 1\n' % os.path.join(folder, 'DONE-k1'),
                            encoding='utf-8')
        self.check_not_evidence(rig, watcher)

    def test_full_output_but_an_exit_code_other_than_0_or_1(self):
        rig, watcher, _ = self.rig_with('shift 4\n"$@"\nexit 3\n')
        self.check_not_evidence(rig, watcher)

    def test_a_call_that_times_out(self):
        rig, watcher, _ = self.rig_with('exec sleep 5\n', call_timeout=0.5)
        self.check_not_evidence(rig, watcher)

    def test_a_failed_call_still_lets_the_clock_prune(self):
        rig, watcher, _ = self.rig_with('exit 1\n')
        rig.now[0] = T0 + 24 * HOUR
        watcher.run_pass()
        self.assertEqual([], watcher.watches())
        self.assertEqual(1, len([l for l in rig.lines if ' STALE ' in l]))


@NEEDS_POSIX
class CapTests(unittest.TestCase):
    """T4: each cap refuses with a sentence; nothing is truncated or dropped."""

    def setUp(self):
        needs_program(self)

    def add(self, rig, *args):
        return rig.main('add', *args)

    def refused_add(self, rig, args, words):
        before = rig.state_bytes()
        listed = rig.main('list')[1]
        code, shown = self.add(rig, *args)
        self.assertEqual(3, code, shown)
        self.assertIn('refused', shown)
        for word in words:
            self.assertIn(word, shown)
        self.assertEqual(before, rig.state_bytes())
        self.assertEqual(listed, rig.main('list')[1])

    def test_watches_cap(self):
        rig = Rig(self, limits={'watches': 2})
        for name in ('a', 'b'):
            self.assertEqual(0, self.add(rig, '--user', 'lane1', '--dir', rig.folder('lane1', name), '--done', 'DONE-' + name)[0])
        self.refused_add(rig, ['--user', 'lane1', '--dir', rig.folder('lane1', 'c'), '--done', 'DONE-c'],
                         ['2 watches', 'cap'])
        self.assertEqual(2, len(rig.main('list')[1].splitlines()))

    def test_names_per_watch_cap(self):
        rig = Rig(self)
        args = ['--user', 'lane1', '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a']
        for name in ('BLOCKED-a', 'BLOCKED-a.md', 'QUESTION-a', 'QUESTIONS-a.md'):
            args += ['--blocked', name]
        self.refused_add(rig, args, ['3 sibling'])

    def test_markers_cap(self):
        rig = Rig(self, limits={'markers': 3})
        self.assertEqual(0, self.add(rig, '--user', 'lane1', '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a',
                                     '--blocked', 'BLOCKED-a')[0])
        self.refused_add(rig, ['--user', 'lane1', '--dir', rig.folder('lane1', 'b'), '--done', 'DONE-b',
                               '--blocked', 'BLOCKED-b'], ['3 markers', 'cap'])

    def test_argument_bytes_cap(self):
        rig = Rig(self, limits={'arg_bytes': 400})
        self.refused_add(rig, ['--user', 'lane1', '--dir', rig.folder('lane1', 'a' * 60, 'b' * 60, 'c' * 60),
                               '--done', 'DONE-' + 'x' * 60, '--blocked', 'BLOCKED-' + 'y' * 60], ['bytes', 'cap'])

    def test_ttl_out_of_range(self):
        rig = Rig(self)
        for hours in ('0', '169', '-1'):
            with self.subTest(hours=hours):
                self.refused_add(rig, ['--user', 'lane1', '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a',
                                       '--ttl-hours', hours], ['1 to 168'])

    def test_a_user_not_in_the_config(self):
        rig = Rig(self)
        self.refused_add(rig, ['--user', 'lane2', '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a'],
                         ['not a configured lane user'])

    def test_too_many_lane_users_refuses_at_start(self):
        rig = Rig(self, users=['lane%d' % n for n in range(1, 10)])
        code, shown = rig.main('list')
        self.assertEqual(2, code)
        self.assertIn('9 lane users', shown)
        self.assertIn('refused to start', shown)

    def test_a_limit_above_its_ceiling_refuses_at_start(self):
        for key, value in (('watches', 251), ('markers', 1001), ('users', 17), ('arg_bytes', 32769), ('watches', 0)):
            with self.subTest(key=key, value=value):
                rig = Rig(self, limits={key: value})
                code, shown = rig.main('list')
                self.assertEqual(2, code)
                self.assertIn('refused to start', shown)
                self.assertIn(key, shown)

    def test_a_state_over_a_cap_refuses_at_start(self):
        rig = Rig(self, limits={'watches': 3})
        for name in ('a', 'b', 'c'):
            self.assertEqual(0, self.add(rig, '--user', 'lane1', '--dir', rig.folder('lane1', name), '--done', 'DONE-' + name)[0])
        document = json.loads(rig.config_path.read_text(encoding='utf-8'))
        document['limits'] = {'watches': 2}
        rig.write_config(document)
        before = rig.state_bytes()
        code, shown = rig.main('run', '--once')
        self.assertEqual(2, code)
        self.assertIn('3 watches', shown)
        self.assertEqual(before, rig.state_bytes())


@NEEDS_POSIX
class OutputTests(unittest.TestCase):
    """T5: one pass line per pass, one line per fired marker, a bounded log, nothing from stat's stderr."""

    def setUp(self):
        needs_program(self)

    def test_one_pass_line_per_pass_in_stdout_and_in_the_log(self):
        users = ['lane%d' % n for n in range(1, 9)]
        rig = Rig(self, users=users, limits={'watches': 250, 'markers': 1000})
        watcher = rig.watcher()
        watcher.run_pass()
        for n in range(250):
            user = users[n % 8]
            watcher.add(user, rig.folder(user, 't%d' % n), 'DONE-t%d' % n,
                        ['BLOCKED-t%d' % n, 'QUESTION-t%d' % n, 'QUESTIONS-t%d' % n])
        watcher.run_pass()
        rig.touch(os.path.join(rig.roots['lane1'], 't0', 'DONE-t0'))
        rig.touch(os.path.join(rig.roots['lane2'], 't1', 'BLOCKED-t1'))
        watcher.run_pass()
        for lines in (rig.lines, rig.log_lines()):
            self.assertEqual(3, len(pass_lines(lines)))
            self.assertEqual(['0', '0', '2'], [field(l, 'fired') for l in pass_lines(lines)])
            self.assertEqual(2, len([l for l in lines if ' FIRED ' in l]))
            self.assertEqual(5, len(lines))
            self.assertFalse([l for l in lines if 'No such file' in l or 'cannot' in l])
        for line in rig.lines:
            self.assertLessEqual(len(line.encode('utf-8')), 1024)

    def test_the_log_rotates_once_and_stays_bounded(self):
        rig = Rig(self)
        log = rig.home / 'donewatch.log'
        watcher = rig.watcher()
        for _ in range(3):
            log.write_bytes(b'x' * (donewatch.LOG_MAX_BYTES - 10) + b'\n')
            os.chmod(log, 0o600)
            watcher.run_pass()
            self.assertTrue((rig.home / 'donewatch.log.1').exists())
            self.assertEqual(1, len(rig.log_lines()))
            total = log.stat().st_size + (rig.home / 'donewatch.log.1').stat().st_size
            self.assertLessEqual(total, 2 * donewatch.LOG_MAX_BYTES)
        self.assertEqual(256 * 1024, donewatch.LOG_MAX_BYTES)

    def test_a_log_that_is_a_symbolic_link_is_not_followed(self):
        rig = Rig(self)
        target = rig.base / 'elsewhere'
        target.write_text('', encoding='utf-8')
        os.symlink(target, rig.home / 'donewatch.log')
        rig.watcher().run_pass()
        self.assertEqual('', target.read_text(encoding='utf-8'))
        self.assertEqual(1, len(pass_lines(rig.lines)))


@NEEDS_POSIX
class SafetyTests(unittest.TestCase):
    def setUp(self):
        needs_program(self)

    def test_t6_a_path_or_name_with_shell_metacharacters_is_refused(self):
        rig = Rig(self)
        root = rig.roots['lane1']
        good = rig.folder('lane1', 'a')
        cases = [(root + '/a;b', 'DONE-a'), (root + '/$(x)', 'DONE-a'), (root + '/a`id`', 'DONE-a'),
                 (root + '/a b', 'DONE-a'), (root + '/a*', 'DONE-a'), (root + '/a?', 'DONE-a'),
                 (root + "/a'b", 'DONE-a'), (root + '/a"b', 'DONE-a'), (root + '/a\nb', 'DONE-a'),
                 (root + '/..', 'DONE-a'), (root + '/a/../b', 'DONE-a'), (root + '/-a', 'DONE-a'),
                 ('~/work/a', 'DONE-a'), (str(rig.base / 'elsewhere'), 'DONE-a'),
                 (root, 'DONE-a'), (root + '/a/b/c/d', 'DONE-a'), (root + '/a/', 'DONE-a'),
                 (good, 'DONE-a;b'), (good, 'DONE-$(x)'), (good, 'DONE-a b'), (good, '-DONE-a'), (good, 'DONE-*'),
                 (good, 'done-a'), (good, 'DONE-'), (good, 'DONE-a/b'), (good, 'DONE-a\n'), (good, 'id_rsa'),
                 (good, '.DONE-a')]
        before = rig.state_bytes()
        for folder, name in cases:
            with self.subTest(folder=folder, name=name):
                # --opt=value, so that a value starting with '-' reaches the program rather than argparse.
                code, shown = rig.main('add', '--user=lane1', '--dir=' + folder, '--done=' + name)
                self.assertEqual(3, code, shown)
                self.assertIn('refused', shown)
                code, shown = rig.main('add', '--user=lane1', '--dir=' + good, '--done=DONE-ok', '--blocked=' + name)
                self.assertEqual(3, code, (name, shown))
        self.assertEqual(before, rig.state_bytes())

    def test_t6_a_hand_edited_state_with_a_bad_path_refuses_to_start_naming_only_the_id(self):
        rig = Rig(self)
        self.assertEqual(0, rig.main('add', '--user', 'lane1', '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a')[0])
        path = rig.home / 'donewatch.state.json'
        document = json.loads(path.read_text(encoding='utf-8'))
        document['watches'][0]['dir'] = rig.roots['lane1'] + '/a;touch PWNED'
        path.write_text(json.dumps(document), encoding='utf-8')
        os.chmod(path, 0o600)
        code, shown = rig.main('run', '--once')
        self.assertEqual(2, code)
        self.assertIn(document['watches'][0]['id'], shown)
        self.assertNotIn('PWNED', shown)
        self.assertEqual([], rig.sudo_calls())

    def test_t6_the_subprocess_gets_a_list_and_a_minimal_environment(self):
        rig = Rig(self)
        watcher = rig.watcher()
        watcher.add('lane1', rig.folder('lane1', 'a'), 'DONE-a')
        seen = []
        real = subprocess.Popen

        def spy(argv, **kwargs):
            seen.append((argv, kwargs))
            return real(argv, **kwargs)
        with mock.patch.object(donewatch.subprocess, 'Popen', side_effect=spy):
            watcher.run_pass()
        [(argv, kwargs)] = seen
        self.assertIsInstance(argv, list)
        self.assertFalse(kwargs.get('shell'))
        self.assertEqual({'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}, kwargs.get('env'))
        self.assertEqual(subprocess.DEVNULL, kwargs.get('stdin'))
        self.assertEqual(subprocess.DEVNULL, kwargs.get('stderr'))  # never collected, so it needs no bound
        self.assertEqual([donewatch.CALL_TIMEOUT], [timeout for _, timeout in rig.ran])

    def test_t7_a_marker_that_is_a_symbolic_link_is_refused_never_fired(self):
        rig = Rig(self)
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a', 'out')
        real = rig.base / 'real-file'
        real.write_text('', encoding='utf-8')
        os.symlink(real, os.path.join(folder, 'DONE-a'))
        wid = watcher.add('lane1', folder, 'DONE-a')
        watcher.run_pass()
        self.assertEqual([], [l for l in rig.lines if ' FIRED ' in l])
        refused = [l for l in rig.lines if ' REFUSED ' in l]
        self.assertEqual(1, len(refused))
        self.assertIn('REFUSED refused-not-regular lane1 %s %s' % (folder, wid), refused[0])
        self.assertEqual([], watcher.watches())

    def test_t7_a_middle_directory_that_is_a_symbolic_link_is_refused(self):
        rig = Rig(self)
        watcher = rig.watcher()
        elsewhere = rig.base / 'elsewhere' / 'out'
        elsewhere.mkdir(parents=True)
        (elsewhere / 'DONE-a').write_text('', encoding='utf-8')
        os.symlink(rig.base / 'elsewhere', os.path.join(rig.roots['lane1'], 'link'))
        folder = os.path.join(rig.roots['lane1'], 'link', 'out')
        watcher.add('lane1', folder, 'DONE-a')
        watcher.run_pass()
        self.assertEqual([], [l for l in rig.lines if ' FIRED ' in l])
        self.assertEqual(1, len([l for l in rig.lines if ' REFUSED refused-not-directory ' in l]))

    def test_t7_a_marker_that_is_a_directory_is_refused(self):
        rig = Rig(self)
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a')
        os.mkdir(os.path.join(folder, 'DONE-a'))
        watcher.add('lane1', folder, 'DONE-a')
        watcher.run_pass()
        self.assertEqual(1, len([l for l in rig.lines if ' REFUSED refused-not-regular ' in l]))

    def test_t8_a_pass_opens_only_its_own_files(self):
        rig = Rig(self)
        folder = rig.folder('lane1', 'a')
        rig.main('add', '--user', 'lane1', '--dir', folder, '--done', 'DONE-a', '--blocked', 'BLOCKED-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        opened = []
        real_open, real_os_open = builtins.open, os.open

        def spy_open(file, *args, **kwargs):
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        def spy_os_open(path, *args, **kwargs):
            opened.append(str(path))
            return real_os_open(path, *args, **kwargs)
        with mock.patch.object(builtins, 'open', spy_open), mock.patch.object(os, 'open', spy_os_open):
            code, shown = rig.main('run', '--once')
        self.assertEqual(0, code, shown)
        self.assertEqual(1, len([l for l in shown.splitlines() if ' FIRED ' in l]))
        own = {str(rig.home / name) for name in ('donewatch.json', 'donewatch.state.json', 'donewatch.log',
                                                 'donewatch.log.1', 'donewatch.lock', 'donewatch.run.lock')}
        self.assertIn(str(rig.home / 'donewatch.run.lock'), opened)
        for path in opened:
            self.assertTrue(path in own or path.startswith(str(rig.home / 'donewatch.state.json.tmp-'))
                            or path == os.devnull, path)
        self.assertFalse([p for p in opened if p.startswith(rig.roots['lane1'])])


class PlatformTests(unittest.TestCase):
    """These run on EVERY system: a test here needs no POSIX facility, or carries its own skip."""

    def setUp(self):
        needs_program(self)

    def test_the_interval_has_a_floor(self):
        self.assertEqual(60, donewatch.INTERVAL_FLOOR)
        self.assertEqual(60, donewatch.effective_interval(1))
        self.assertEqual(60, donewatch.effective_interval(0))
        self.assertEqual(300, donewatch.effective_interval(300))
        self.assertEqual(300, donewatch.DEFAULT_INTERVAL)

    def test_the_defaults(self):
        self.assertEqual({'watches': 100, 'markers': 400, 'users': 8, 'arg_bytes': 32768}, donewatch.DEFAULTS)
        self.assertEqual({'watches': 250, 'markers': 1000, 'users': 16, 'arg_bytes': 32768}, donewatch.CEILINGS)
        self.assertEqual(24, donewatch.TTL_DEFAULT_HOURS)

    def test_t6_no_shell_is_ever_built(self):
        source = PROGRAM.read_text(encoding='utf-8')
        tree = ast.parse(source)
        for needle in ('shell=True', 'os.system', 'os.popen', 'sh -c', "'-c'", 'os.exec', 'os.spawn'):
            self.assertNotIn(needle, source)
        runs = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and \
                    isinstance(node.func.value, ast.Name) and node.func.value.id == 'subprocess':
                self.assertEqual('Popen', node.func.attr)  # the one that can bound the output while it is read
                runs += 1
                for keyword in node.keywords:
                    self.assertNotEqual('shell', keyword.arg)
                self.assertFalse(isinstance(node.args[0], (ast.Constant, ast.JoinedStr, ast.BinOp)))
        self.assertEqual(1, runs)

    def test_a_system_that_is_not_posix_is_refused_before_anything_is_opened(self):
        rig = Rig(self)
        config, touched = rig.config_path, []

        def spied(real):
            def look(path, *args, **more):
                if str(path).startswith(str(rig.base)):  # not what argparse looks up for its messages
                    touched.append((real.__name__, str(path)))
                return real(path, *args, **more)
            return look
        for path in (config, rig.home / 'missing' / '..' / 'donewatch.json', rig.home / 'missing' / 'donewatch.json'):
            with self.subTest(path=str(path.relative_to(rig.base))):
                rig.config_path = path
                spies = {name: spied(getattr(os, name)) for name in ('open', 'stat', 'lstat', 'readlink', 'scandir')}
                with mock.patch.object(os, 'name', 'nt'), mock.patch.multiple(os, **spies), \
                        mock.patch.object(builtins, 'open', spied(open)):
                    code, shown = rig.main('list')
                self.assertEqual([], touched)
                self.assertEqual(2, code)
                self.assertIn('cannot be checked on this system', shown)
                self.assertEqual(1, len(shown.splitlines()))

    def test_t9_no_module_level_import_is_posix_only(self):
        for path in (PROGRAM, Path(__file__)):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in tree.body:
                nodes = [node]
                if isinstance(node, ast.Try):
                    nodes = node.body + [n for h in node.handlers for n in h.body]
                for item in nodes:
                    modules = [alias.name for alias in item.names] if isinstance(item, ast.Import) else \
                        [item.module] if isinstance(item, ast.ImportFrom) else []
                    self.assertFalse({m.split('.')[0] for m in modules} & POSIX_ONLY, (path.name, modules))

    def test_t9_it_imports_with_fcntl_and_pwd_blocked(self):
        # Written as bytes: on Windows print() would end the line with CR LF.
        code = ('import sys; sys.modules["fcntl"] = None; sys.modules["pwd"] = None; '
                'sys.path.insert(0, %r); import donewatch; sys.stdout.buffer.write(b"imported\\n")' % str(PROGRAM.parent))
        done = subprocess.run([sys.executable, '-I', '-c', code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=60)
        self.assertEqual((0, b'imported\n'), (done.returncode, done.stdout), done.stderr)

    @unittest.skipUnless(os.name == 'posix', 'permissions are checked on POSIX only')
    def test_t9_a_config_that_is_a_link_readable_by_others_or_unknown_is_refused(self):
        rig = Rig(self)
        os.chmod(rig.config_path, 0o640)
        code, shown = rig.main('list')
        self.assertEqual((2, True), (code, 'chmod 600' in shown))
        os.chmod(rig.config_path, 0o600)
        link = rig.home / 'link.json'
        os.symlink(rig.config_path, link)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(2, donewatch.main(['--config', str(link), 'list']))
        self.assertIn('symbolic link', out.getvalue())
        for extra in ({'token': 'x'}, {'interval': 5}):
            with self.subTest(extra=extra):
                rig2 = Rig(self, extra=extra)
                code, shown = rig2.main('list')
                self.assertEqual(2, code)
                self.assertIn('unknown field', shown)


@NEEDS_POSIX
class CommandTests(unittest.TestCase):
    def setUp(self):
        needs_program(self)

    def test_add_list_remove(self):
        rig = Rig(self)
        folder = rig.folder('lane1', 'k754plan', 'out')
        code, shown = rig.main('add', '--user', 'lane1', '--dir', folder, '--done', 'DONE-k754plan',
                               '--blocked', 'BLOCKED-k754plan.md')
        self.assertEqual(0, code, shown)
        wid = shown.split()[-1]
        self.assertRegex(wid, r'^w-[0-9a-f]{12}$')
        self.assertEqual(0o600, stat.S_IMODE((rig.home / 'donewatch.state.json').stat().st_mode))
        code, listed = rig.main('list')
        self.assertEqual(0, code)
        self.assertIn(wid, listed)
        self.assertIn('DONE-k754plan', listed)
        self.assertIn('BLOCKED-k754plan.md', listed)
        self.assertEqual([], rig.sudo_calls())
        self.assertEqual(3, rig.main('remove', 'w-000000000000')[0])
        self.assertEqual(0, rig.main('remove', wid)[0])
        self.assertEqual('', rig.main('list')[1])

    def test_run_once_through_main(self):
        rig = Rig(self)
        folder = rig.folder('lane1', 'a')
        rig.main('add', '--user', 'lane1', '--dir', folder, '--done', 'DONE-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        code, shown = rig.main('run', '--once')
        self.assertEqual(0, code, shown)
        self.assertIn(' FIRED done lane1 ', shown)
        self.assertEqual(1, len(pass_lines(shown.splitlines())))

    def test_a_second_run_is_refused_while_one_holds_the_run_lock(self):
        rig = Rig(self)
        first = rig.watcher()
        with first.run_lock():
            code, shown = rig.main('run', '--once')
        self.assertEqual(2, code)
        self.assertIn('already running', shown)
        self.assertEqual(0, rig.main('run', '--once')[0])


def record(path, mode='81a4', mtime=1_700_000_000):
    """One line as ``stat --printf='%f %Y %n\\n'`` prints it; 81a4 is a regular file, 41ed a directory."""
    return '%s %s %s' % (mode, mtime, path)


@NEEDS_POSIX
class EvidenceTests(unittest.TestCase):
    """Round 2: a watch is judged only on whole, consistent evidence (RC 1 and 2, M5, C-R754-09)."""

    def setUp(self):
        needs_program(self)
        self.rig = Rig(self)
        self.watcher = self.rig.watcher()
        self.root = self.rig.roots['lane1']
        self.folder = self.rig.folder('lane1', 'k1', 'out')
        self.marker = os.path.join(self.folder, 'DONE-k1')
        self.chain = [record(self.root, '41ed'), record(os.path.join(self.root, 'k1'), '41ed'),
                      record(self.folder, '41ed')]

    def verdicts(self):
        return [l for l in self.rig.lines if ' FIRED ' in l or ' REFUSED ' in l or ' STALE ' in l]

    def check_no_evidence(self, errors):
        self.watcher.run_pass()
        self.assertEqual([], self.verdicts())
        self.assertEqual(1, len(self.watcher.watches()))
        self.assertEqual(errors, field(last_pass(self.rig.lines), 'errors'))

    def test_the_canned_answer_fires_when_it_is_whole(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        self.rig.answer(self.chain + [record(self.marker)], code=0)
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done ' in l]))

    def test_a_marker_without_its_middle_directory_does_not_fire(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        self.rig.answer([self.chain[0], self.chain[2], record(self.marker)])
        self.check_no_evidence('0')

    def test_a_marker_without_its_own_folder_does_not_fire(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        self.rig.answer(self.chain[:2] + [record(self.marker)])
        self.check_no_evidence('0')

    def test_a_watch_with_a_missing_directory_is_still_pruned_by_the_ttl(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ttl_hours=1)
        self.rig.answer(self.chain[:1] + [record(self.marker)])
        self.rig.now[0] = T0 + HOUR
        self.watcher.run_pass()
        self.assertEqual([' STALE '], [' %s ' % l.split()[2] for l in self.verdicts()])
        self.assertEqual([], self.watcher.watches())

    def test_a_truncated_last_line_does_not_fire_the_shorter_sibling(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ['BLOCKED-k1.md', 'BLOCKED-k1'])
        self.rig.answer(self.chain + [record(os.path.join(self.folder, 'BLOCKED-k1'))], ending='')
        self.check_no_evidence('1')

    def test_a_path_reported_twice_voids_the_call(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        self.rig.answer(self.chain + [record(self.marker, '41ed'), record(self.marker)])
        self.check_no_evidence('1')

    def test_a_malformed_line_voids_the_call(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        for bad in ('stat: something', '', '81a4 12', '0x81a4 1 ' + self.marker, '81a4 1_0 ' + self.marker):
            with self.subTest(bad=bad):
                self.rig.answer(self.chain + [bad, record(self.marker)])
                self.check_no_evidence('1')

    def test_an_mtime_outside_signed_64_bit_seconds_voids_the_call(self):
        for mtime in (2 ** 63, 10 ** 19, 10 ** 20 - 1, -1, -5):
            with self.subTest(mtime=mtime):
                self.setUp()
                self.watcher.add('lane1', self.folder, 'DONE-k1')
                self.rig.answer(self.chain + [record(self.marker, mtime=mtime)])
                self.check_no_evidence('1')
        for mtime in (0, 2 ** 63 - 1):
            with self.subTest(mtime=mtime):
                self.setUp()
                self.watcher.add('lane1', self.folder, 'DONE-k1')
                self.rig.answer(self.chain + [record(self.marker, mtime=mtime)])
                self.watcher.run_pass()
                self.assertEqual(1, len([l for l in self.verdicts() if l.endswith(' mtime=%d' % mtime)]))

    def test_a_mode_without_a_known_file_type_voids_the_call(self):
        # No type bits, two types that do not exist, and a regular file with bits above the 16 of a mode.
        for mode in ('1a4', '0', '31a4', 'f1a4', '181a4', 'ffff81a4'):
            for place in ('marker', 'folder'):
                with self.subTest(mode=mode, place=place):
                    self.setUp()
                    self.watcher.add('lane1', self.folder, 'DONE-k1')
                    self.rig.answer(self.chain + [record(self.marker, mode)] if place == 'marker' else
                                    self.chain[:2] + [record(self.folder, mode), record(self.marker)])
                    self.check_no_evidence('1')

    def test_every_real_wrong_type_is_still_refused_as_a_wrong_type(self):
        for mode in ('a1ff', '11a4', '41ed', 'c1ed', '21b6', '61b0'):  # link, FIFO, folder, socket, char, block
            with self.subTest(mode=mode):
                self.setUp()
                self.watcher.add('lane1', self.folder, 'DONE-k1')
                self.rig.answer(self.chain + [record(self.marker, mode)])
                self.watcher.run_pass()
                self.assertEqual(['refused-not-regular'], [l.split()[3] for l in self.verdicts()])
                self.assertEqual('0', field(last_pass(self.rig.lines), 'errors'))

    def test_a_real_fifo_is_refused_and_never_opened(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        os.mkfifo(self.marker)
        self.watcher.run_pass()
        self.assertEqual(['refused-not-regular'], [l.split()[3] for l in self.verdicts()])

    def test_a_record_nobody_asked_for_voids_the_call(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1')
        self.rig.answer(self.chain + [record(self.marker), record(self.marker + 'x')])
        self.check_no_evidence('1')

    def test_exit_0_with_a_record_missing_voids_the_call(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ['BLOCKED-k1.md'])
        self.rig.answer(self.chain + [record(self.marker)], code=0)
        self.check_no_evidence('1')

    def test_exit_1_with_a_marker_missing_is_ordinary(self):
        self.watcher.add('lane1', self.folder, 'DONE-k1', ['BLOCKED-k1.md'])
        self.rig.answer(self.chain + [record(self.marker)], code=1)
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done ' in l]))
        self.assertEqual('0', field(last_pass(self.rig.lines), 'errors'))

    def two_roots(self):
        other = str(self.rig.base / 'lanes' / 'lane1' / 'other')
        self.rig.write_config({'users': {'lane1': [self.root, other]}})
        watcher = self.rig.watcher()
        watcher.add('lane1', self.folder, 'DONE-k1')
        wid = accepted(self, lambda: watcher.add('lane1', other + '/k2/out', 'DONE-k2'))
        self.rig.touch(self.marker)
        return watcher, other, wid

    def test_a_root_that_is_no_directory_refuses_only_its_own_watches(self):
        for name, make in (('file', lambda path: Path(path).touch()), ('link', lambda path: os.symlink(self.root, path))):
            with self.subTest(name=name):
                self.setUp()
                watcher, other, wid = self.two_roots()
                make(other)
                watcher.run_pass()
                self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done ' in l]), self.rig.lines)
                refused = [l for l in self.rig.lines if ' REFUSED ' in l]
                self.assertEqual(1, len(refused))
                self.assertIn(' REFUSED refused-not-directory lane1 %s/k2/out %s' % (other, wid), refused[0])
                self.assertEqual(('1', '0'), tuple(field(last_pass(self.rig.lines), n) for n in ('calls', 'errors')))
                self.assertEqual([], watcher.watches())

    def test_a_missing_root_record_still_voids_the_whole_call(self):
        watcher, _, _ = self.two_roots()
        watcher.run_pass()
        self.assertEqual([], self.verdicts())
        self.assertEqual('1', field(last_pass(self.rig.lines), 'errors'))
        self.assertEqual(2, len(watcher.watches()))


@NEEDS_POSIX
class RunnerTests(unittest.TestCase):
    """M6: stdout is bounded WHILE it is read; stderr is never collected; a call that will not die is not repeated."""

    def setUp(self):
        needs_program(self)

    def runner(self):
        self.assertTrue(hasattr(donewatch, 'Runner'), 'the program has no bounded runner')
        return donewatch.Runner()

    def test_an_ignored_sigchld_does_not_hide_a_bad_exit_status(self):
        rig = Rig(self)
        folder = rig.folder('lane1', 'a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        rig.sudo.write_text('#!/bin/sh\nshift 4\n"$@"\nexit 7\n', encoding='utf-8')  # a whole answer, then a bad end
        watcher = rig.watcher()
        watcher.add('lane1', folder, 'DONE-a')
        with ignored_sigchld():
            watcher.run_pass()
            self.assertIs(signal.SIG_IGN, signal.getsignal(signal.SIGCHLD))
        self.assertEqual([], [l for l in rig.lines if ' FIRED ' in l])
        self.assertEqual('1', field(last_pass(rig.lines), 'errors'))
        self.assertEqual(1, len(watcher.watches()))

    @in_fresh_interpreter
    def test_an_interrupt_at_the_sigchld_swap_waits_and_the_call_itself_is_not_masked(self):
        for name in INTERRUPTS:
            for to in (signal.SIG_DFL, signal.SIG_IGN):
                with self.subTest(name=name, to=to):
                    number, notes, before = getattr(signal, name), [], blocked()
                    with ignored_sigchld(), stopping(number):
                        with signal_after(signal, 'signal', swap(to), number, notes):
                            stopped = raised(lambda: self.runner()(['/bin/true', '--'], 5))
                        self.assertIs(signal.SIG_IGN, signal.getsignal(signal.SIGCHLD))
                    self.assertEqual((Stopped, [True], before), (stopped, notes, blocked()))
        with ignored_sigchld():  # a program that is started meanwhile must not be born with the signals blocked
            code, output = self.runner()(['/bin/grep', 'SigBlk', '/proc/self/status', '--'], 5)
        mask = int(output.split(b':')[1].split()[0], 16)
        self.assertEqual([], [name for name in INTERRUPTS if mask >> (getattr(signal, name) - 1) & 1])

    @in_fresh_interpreter
    def test_an_interrupted_call_puts_the_ignored_sigchld_back(self):
        argv, me, mask = ['/bin/true', '--'], os.getpid(), blocked()

        def state():
            return signal.getsignal(signal.SIGCHLD), blocked()
        with self.subTest(name='the mask fails in the cleanup'):
            collect = staticmethod(mock.Mock(side_effect=KeyboardInterrupt))
            with ignored_sigchld(), mock.patch.object(donewatch.Runner, 'collect', collect), \
                    mask_calls(only_the_first):
                stopped = raised(lambda: self.runner()(argv, 5))
                self.assertEqual((KeyboardInterrupt, (signal.SIG_IGN, mask)), (stopped, state()))
        with self.subTest(name='an interrupt keeps the mask off'):
            notes = []
            with ignored_sigchld(), stopping(signal.SIGINT), \
                    signal_after(signal, 'signal', swap(signal.SIG_IGN), signal.SIGINT, notes), \
                    mask_calls(lambda count: os.kill(me, signal.SIGINT) if count == 2 else None):
                stopped = raised(lambda: self.runner()(argv, 5))
                self.assertEqual((Stopped, (signal.SIG_IGN, mask)), (stopped, state()))
            self.assertEqual([True], notes, 'the cleanup was not masked')

        def outside(frame):  # what an interrupt inside the call leaves of a new program is not at issue
            return frame.f_code.co_name not in ('__call__', 'collect')
        sweep = Sweep(donewatch.guarded.__code__.co_filename)
        while True:
            runner = self.runner()
            with ignored_sigchld(), stopping(signal.SIGINT):
                stopped = raised(lambda: sweep.run(lambda: runner(argv, 5), outside))
                found = state()
            if not sweep.at:
                break
            self.assertEqual((Stopped, (signal.SIG_IGN, mask)), (stopped, found), sweep.at)
        self.assertGreater(len(sweep.places), 20)

    @in_fresh_interpreter
    def test_an_interrupt_at_any_line_of_the_wait_for_a_call_leaves_no_descriptor(self):
        gc.disable()  # it must not take a collection
        self.addCleanup(gc.enable)
        sweep = Sweep(donewatch.guarded.__code__.co_filename, selectors.__file__)

        def waits(frame):
            return any(name == 'collect' for name, _ in sweep.stack(frame))
        while True:
            runner, before = self.runner(), open_fds()
            with stopping(signal.SIGINT):
                stopped = raised(lambda: sweep.run(lambda: runner(['/bin/echo', 'x', '--'], 5), waits))
            left = sorted(open_fds() - before)
            for fd in left:
                os.close(fd)
            if not sweep.at:
                break
            self.assertEqual((Stopped, []), (stopped, left), sweep.at)
        self.assertGreater(len(sweep.places), 20)

    def test_a_flood_is_cut_off_while_it_is_still_being_written(self):
        rig = Rig(self)
        finished = rig.base / 'finished'
        rig.sudo.write_text('#!/bin/sh\nshift 4\n"$@"\nhead -c 4194304 /dev/zero\necho x > %s\n' % finished,
                            encoding='utf-8')
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a')
        watcher.add('lane1', folder, 'DONE-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        started = time.monotonic()
        watcher.run_pass()
        self.assertLess(time.monotonic() - started, donewatch.CALL_TIMEOUT / 2)
        self.assertFalse(finished.exists(), 'all 4 MiB were collected before the limit was checked')
        self.assertEqual([], [l for l in rig.lines if ' FIRED ' in l])
        self.assertEqual('1', field(last_pass(rig.lines), 'errors'))

    def test_the_limit_is_exact_and_what_came_before_it_is_discarded(self):
        run = self.runner()
        for size, whole in ((donewatch.OUTPUT_LIMIT, True), (donewatch.OUTPUT_LIMIT + 1, False)):
            with self.subTest(size=size):
                answer = run(['/usr/bin/head', '-c', str(size), '--', '/dev/zero'], 10)
                self.assertEqual((0, size) if whole else None, answer and (answer[0], len(answer[1])))

    def test_a_flood_of_errors_neither_blocks_nor_hides_a_good_answer(self):
        rig = Rig(self, sudo_body='head -c 1048576 /dev/zero >&2\nshift 4\nexec "$@"\n')
        watcher = rig.watcher(call_timeout=10)
        folder = rig.folder('lane1', 'a')
        watcher.add('lane1', folder, 'DONE-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        watcher.run_pass()
        self.assertEqual(1, len([l for l in rig.lines if ' FIRED done ' in l]))

    def test_a_call_that_cannot_be_killed_ends_the_wait_and_is_not_repeated(self):
        """sudo runs as root, so the PM's kill may be refused (EPERM): never hang on it, never start one more."""
        self.runner()
        rig = Rig(self)
        rig.sudo.write_text('#!/bin/sh\necho call >> %s\nexec sleep 30\n' % rig.calls, encoding='utf-8')
        watcher = rig.watcher(call_timeout=0.3)
        watcher.add('lane1', rig.folder('lane1', 'a'), 'DONE-a')
        started_processes, real = [], subprocess.Popen

        def spy(argv, **kwargs):
            started_processes.append(real(argv, **kwargs))
            self.addCleanup(end, started_processes[-1])
            return started_processes[-1]

        def end(process):
            if process.poll() is None:
                os.kill(process.pid, 9)
                process.wait()
        started = time.monotonic()
        with mock.patch.object(donewatch.subprocess, 'Popen', side_effect=spy), \
                mock.patch.object(real, 'kill', side_effect=PermissionError(1, 'Operation not permitted')):
            watcher.run_pass()
            watcher.run_pass()
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(1, len(started_processes))
        self.assertEqual(['1', '1'], [field(l, 'errors') for l in pass_lines(rig.lines)])
        for name, counted in (('calls', ['1', '1']), ('launched', ['1', '0']), ('sudo', ['1', '0'])):
            self.assertEqual(counted, [field(l, name) for l in pass_lines(rig.lines)], name)
        self.assertEqual(1, len(watcher.watches()))
        end(started_processes[0])
        rig.sudo.write_text('#!/bin/sh\nshift 4\nexec "$@"\n', encoding='utf-8')
        watcher.call_timeout = 10
        watcher.run_pass()
        self.assertEqual(('0', '1', '1'), tuple(field(last_pass(rig.lines), n) for n in ('errors', 'launched', 'sudo')))

    @NEEDS_PROC
    def test_a_program_that_cannot_be_started_is_an_attempt_and_no_launch(self):
        rig = Rig(self, users=['lane1', 'lane2'])
        watcher = rig.watcher(own_user='lane2')
        for user in ('lane1', 'lane2'):
            watcher.add(user, rig.folder(user, 'a'), 'DONE-a')
        rig.sudo.unlink()
        watcher.run_pass()
        line = last_pass(rig.lines)
        self.assertEqual(('1', '0', '0', '1'), tuple(field(line, n) for n in ('calls', 'launched', 'sudo', 'errors')))


def accepted(test, action):
    """The result of ``action``; a refusal is an assertion failure, never an error."""
    try:
        return action()
    except donewatch.Refused as error:
        test.fail('refused: %s' % error)


def inode(info):
    return info.st_dev, info.st_ino


def altered(paths, **changed):
    """``os.lstat`` and ``os.fstat`` as if these paths had another st_uid or st_dev."""
    places = {'st_dev': 2, 'st_uid': 4}
    targets = {inode(os.lstat(path)) for path in paths}

    def seen_so(real):
        def look(target, **more):
            info = real(target, **more)
            if inode(info) not in targets:
                return info
            fields, named = info.__reduce__()[1]
            fields = list(fields)
            for name, step in changed.items():
                fields[places[name]] += step
            return os.stat_result(fields, named)
        return look
    return mock.patch.multiple(os, lstat=seen_so(os.lstat), fstat=seen_so(os.fstat))


def of_another_user(*paths):
    """As if another account owned these paths: a test cannot chown."""
    return altered(paths, st_uid=1)


@contextlib.contextmanager
def recorded_looks():
    """The inodes opened or looked at by name meanwhile, in this process or in a child of it; filled in at the end."""
    found, real_open, real_fstat = set(), os.open, os.fstat
    handle, notes = tempfile.mkstemp(prefix='looks')
    os.close(handle)

    def note(info):
        fd = real_open(notes, os.O_WRONLY | os.O_APPEND)
        os.write(fd, b'%d %d\n' % inode(info))
        os.close(fd)

    def opened(*args, **more):
        fd = real_open(*args, **more)
        note(real_fstat(fd))
        return fd

    def looked(real):
        def look(*args, **more):
            info = real(*args, **more)
            note(info)
            return info
        return look
    try:
        with mock.patch.multiple(os, open=opened, stat=looked(os.stat), lstat=looked(os.lstat)):
            yield found
    finally:
        found.update(tuple(map(int, line.split())) for line in Path(notes).read_text(encoding='utf-8').splitlines())
        os.unlink(notes)


def open_fds():
    """This process's open descriptors, without the one that the listing itself uses."""
    found = set()
    for name in os.listdir('/dev/fd'):
        with contextlib.suppress(OSError):
            os.fstat(int(name))
            found.add(int(name))
    return found


@contextlib.contextmanager
def recorded_forks():
    """The children this process forks meanwhile."""
    pids, real = [], os.fork

    def fork():
        pid = real()
        if pid:
            pids.append(pid)
        return pid
    with mock.patch.object(os, 'fork', fork):
        yield pids


@contextlib.contextmanager
def ignored_sigchld():
    """As if whoever started this program had SIGCHLD ignored: the system then reaps children and tells nobody."""
    before = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGCHLD, before)


class Stopped(BaseException):
    """What a signal raises in these tests, as Ctrl-C raises KeyboardInterrupt."""


INTERRUPTS = ('SIGINT', 'SIGTERM', 'SIGHUP')


@contextlib.contextmanager
def stopping(number):
    """The signal raises Stopped, wherever the program is when it is delivered."""
    def stop(*_):
        raise Stopped
    before = signal.signal(number, stop)
    try:
        yield
    finally:
        signal.signal(number, before)


def blocked():
    """The signals this process blocks."""
    return signal.pthread_sigmask(signal.SIG_BLOCK, ())


def raised(action):
    """The type of what ``action`` raises, interrupts too, or None."""
    try:
        action()
    except BaseException as error:
        return type(error)


@contextlib.contextmanager
def signal_after(owner, name, when, number, notes):
    """Sends ``number`` as soon as the first real call of ``owner.name`` that ``when`` picks has returned.

    ``notes`` then says whether it was pending inside that window; it stays empty if the signal was delivered there.
    """
    real, me, sent = getattr(owner, name), os.getpid(), []

    def call(*args, **more):
        chosen = not sent and os.getpid() == me and when(*args)
        result = real(*args, **more)
        if chosen and os.getpid() == me:  # after a fork, only one of the two sends it
            sent.append(1)
            os.kill(me, number)
            notes.append(number in signal.sigpending())
        return result
    with mock.patch.object(owner, name, call):
        yield


@contextlib.contextmanager
def ctrl_c():
    """SIGINT raises KeyboardInterrupt, as in a program that was started in a terminal."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def mask_calls(then):
    """``then(n)`` runs before the n-th time that this process blocks signals; it may raise in place of that."""
    real, me, taken = signal.pthread_sigmask, os.getpid(), []

    def masking(how, signals):
        if how == signal.SIG_BLOCK and signals and os.getpid() == me:
            taken.append(1)
            then(len(taken))
        return real(how, signals)
    return mock.patch.object(signal, 'pthread_sigmask', masking)


def only_the_first(count):
    """For mask_calls(): the mask can be set once, for the start, and never again."""
    if count > 1:
        raise ValueError


class Sweep:
    """Sends SIGINT once in each run, at the first line that had none yet, until every line of ``sources`` had one.

    A place is a line with the lines it was called from, and in guarded() which time it is. It is not a count of lines:
    how often a wait goes round depends on the machine, and a run with fewer rounds would end the sweep too early.
    """

    def __init__(self, *sources):
        self.sources, self.me, self.places, self.names, self.at = sources, os.getpid(), set(), set(), None

    def run(self, action, when=lambda frame: True):
        """What ``action`` returns. ``at`` is then where the signal was sent, or None: there was no new place."""
        usual, times, self.at = sys.gettrace(), {}, None

        def trace(frame, event, _):
            if frame.f_code.co_filename not in self.sources:
                return None
            if event == 'line' and self.at is None and os.getpid() == self.me and when(frame):
                place, name = self.stack(frame), frame.f_code.co_name
                if name == 'guarded':
                    times[place] = times.get(place, 0) + 1
                    place += (times[place],)
                if place not in self.places:
                    self.places.add(place)
                    self.names.add(name)
                    self.at = '%s:%d' % (name, frame.f_lineno)
                    os.kill(self.me, signal.SIGINT)
            return trace
        sys.settrace(trace)
        try:
            return action()
        finally:
            sys.settrace(usual)

    def stack(self, frame):
        found = ()
        while frame:
            if frame.f_code.co_filename in self.sources:
                found += ((frame.f_code.co_name, frame.f_lineno),)
            frame = frame.f_back
        return found


def swap(to):
    return lambda number, handler: number == signal.SIGCHLD and handler == to


def pipe_end(access):
    """Picks the calls whose first argument is an end of a pipe, open for ``access``."""
    def picks(fd, *_):
        fcntl = __import__('fcntl')
        return stat.S_ISFIFO(os.fstat(fd).st_mode) and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == access
    return picks


def is_child(pid):
    """Whether ``pid`` is still a child of this process that nobody reaped (this reaps it if it has ended)."""
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == 0
    except ChildProcessError:
        return False


def is_reaped(pid):
    """Whether ``pid`` is no child of this process any more: not a running one, and not one that waits to be reaped."""
    try:
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return True
    return False


@NEEDS_POSIX
class OwnUserTests(unittest.TestCase):
    """C-R754-20 and -30: the PM's own lookup stays in a tree the PM is shown to own, at the moment it looks."""

    def setUp(self):
        needs_program(self)
        self.rig = Rig(self, users=['lane1', 'lane2'])
        self.root = self.rig.roots['lane1']
        self.watcher = self.rig.watcher(own_user='lane1')
        self.folder = self.rig.folder('lane1', 'a')
        self.rig.touch(os.path.join(self.folder, 'DONE-a'))

    def use_root(self, root):
        self.rig.write_config({'users': {'lane1': [str(root)]}})
        self.watcher = self.rig.watcher(own_user='lane1')

    def elsewhere(self):
        """A tree outside the root, with a marker where a link to it would lead; and all its inodes."""
        base = self.rig.base / 'elsewhere'
        for folder in (base, base / 'a', base / 'out'):
            folder.mkdir(exist_ok=True)
            self.rig.touch(folder / 'DONE-a')
        return base, {inode(os.lstat(path)) for path in [base, *base.rglob('*')]}

    def check_add_refused(self, folder):
        with self.assertRaisesRegex(donewatch.Refused, 'register the lane user'):
            self.watcher.add('lane1', folder, 'DONE-a')
        self.assertEqual([], self.watcher.watches())

    def check_pass(self, verdicts, errors=0, left=0):
        """One pass: its verdict lines (without time and id), its errors, the watches left; no program, no leak."""
        del self.rig.lines[:]
        before = len(open_fds())
        with recorded_forks() as pids:
            self.watcher.run_pass()
        self.assertEqual(before, len(open_fds()), 'descriptors left open')
        self.assertEqual(verdicts, [' '.join(l.split()[2:6]) for l in self.rig.lines if ' donewatch pass ' not in l])
        self.assertEqual(('0', str(errors)), tuple(field(last_pass(self.rig.lines), n) for n in ('calls', 'errors')))
        self.assertEqual(left, len(self.watcher.watches()))
        self.assertEqual([], self.rig.ran)
        self.assertEqual(1, len(pids), 'one child looks for all watches of the own user')
        self.assertRaises(ChildProcessError, os.waitpid, pids[0], os.WNOHANG)

    @NEEDS_PROC
    def test_an_own_user_watch_on_a_root_of_another_uid_is_refused(self):
        with of_another_user(self.root):
            self.check_add_refused(self.folder)

    @NEEDS_PROC
    def test_a_root_of_another_uid_is_no_reason_to_refuse_a_lane_user(self):
        # The SAME root for both users: sudo makes lane2's lookup as lane2, whoever owns the root.
        self.rig.write_config({'users': {'lane1': [self.root], 'lane2': [self.root]}})
        self.watcher = self.rig.watcher(own_user='lane1')
        with of_another_user(self.root):
            self.check_add_refused(self.folder)
            accepted(self, lambda: self.watcher.add('lane2', self.folder, 'DONE-a'))
            self.watcher.run_pass()
        self.assertEqual(['call lane2'], self.rig.sudo_calls())
        self.assertEqual(('1', '0'), tuple(field(last_pass(self.rig.lines), n) for n in ('fired', 'refused')))

    @NEEDS_PROC
    def test_a_real_folder_of_another_uid_is_refused(self):
        if os.lstat('/usr').st_uid == os.getuid():
            self.skipTest('this account owns /usr')
        self.use_root('/usr')
        self.check_add_refused('/usr/lib')

    @NEEDS_PROC
    def test_an_own_user_watch_on_a_root_that_is_not_there_is_refused(self):
        self.use_root(self.rig.base / 'gone')
        self.check_add_refused(str(self.rig.base / 'gone' / 'a'))

    @NEEDS_PROC
    def test_an_own_user_root_that_is_no_real_folder_is_refused_at_add(self):
        target, inodes = self.elsewhere()
        os.symlink(target, self.rig.base / 'link')  # the link itself belongs to this program's user, and so do these
        (self.rig.base / 'file').touch()
        for name in ('link', 'file'):
            with self.subTest(name=name):
                (self.rig.home / 'donewatch.state.json').unlink(missing_ok=True)
                self.use_root(self.rig.base / name)
                with recorded_looks() as looks:
                    self.check_add_refused(str(self.rig.base / name / 'a'))
                self.assertEqual(set(), looks & inodes)

    @NEEDS_PROC
    def test_a_stored_own_user_watch_on_a_root_that_is_no_real_folder_is_refused(self):
        for name, make in (('link', lambda path: os.symlink(target, path)), ('file', lambda path: path.touch())):
            with self.subTest(name=name):
                self.setUp()
                target, inodes = self.elsewhere()
                root = self.rig.base / name
                self.use_root(root)
                (root / 'a').mkdir(parents=True)
                accepted(self, lambda: self.watcher.add('lane1', str(root / 'a'), 'DONE-a'))
                shutil.rmtree(root)
                make(root)
                with recorded_looks() as looks:
                    self.check_pass(['REFUSED refused-not-directory lane1 %s/a' % root])
                self.assertEqual(set(), looks & inodes)

    @NEEDS_PROC
    def test_a_stored_own_user_watch_on_a_root_of_another_uid_is_refused_without_a_call(self):
        wid = self.watcher.add('lane1', self.folder, 'DONE-a')
        with of_another_user(self.root):
            self.watcher.run_pass()
        self.assertEqual([], [l for l in self.rig.lines if ' FIRED ' in l])
        self.assertEqual(1, len([l for l in self.rig.lines
                                 if ' REFUSED refused-root-not-own lane1 %s %s' % (self.folder, wid) in l]))
        self.assertEqual([], self.rig.ran)
        line = last_pass(self.rig.lines)
        self.assertEqual(('0', '1', '0'), tuple(field(line, n) for n in ('calls', 'refused', 'errors')))
        self.assertEqual([], self.watcher.watches())
        self.watcher.add('lane1', self.folder, 'DONE-a')
        with of_another_user(self.root):  # once more, for its descriptors
            self.check_pass(['REFUSED refused-root-not-own lane1 %s' % self.folder])

    @NEEDS_PROC
    def test_a_stored_own_user_watch_on_a_root_that_cannot_be_seen_is_refused(self):
        real = os.open

        def denied(path, *args, **more):
            if str(path) == self.root:
                raise PermissionError(errno.EACCES, 'Permission denied')
            return real(path, *args, **more)
        for name in ('denied', 'gone'):
            with self.subTest(name=name):
                self.setUp()
                self.watcher.add('lane1', self.folder, 'DONE-a')
                if name == 'gone':
                    os.rename(self.root, self.root + '.moved')
                with mock.patch.object(os, 'open', denied if name == 'denied' else real):
                    self.check_pass(['REFUSED refused-root-not-own lane1 %s' % self.folder])

    @NEEDS_PROC
    def test_a_link_on_the_way_is_refused_and_what_it_leads_to_is_never_looked_at(self):
        for segments in (['link'], ['link', 'out'], ['b', 'link'], ['b', 'link', 'out']):
            with self.subTest(segments=segments):
                self.setUp()
                target, inodes = self.elsewhere()
                link = Path(self.root, *segments[:segments.index('link') + 1])
                link.parent.mkdir(exist_ok=True)
                os.symlink(target, link)
                folder = str(Path(self.root, *segments))
                self.watcher.add('lane1', folder, 'DONE-a')
                with recorded_looks() as looks:
                    self.check_pass(['REFUSED refused-not-directory lane1 %s' % folder])
                self.assertEqual(set(), looks & inodes)
                self.assertIn(inode(os.lstat(self.root)), looks)

    @NEEDS_PROC
    def test_a_folder_swapped_for_a_link_during_the_look_leads_nowhere(self):
        real = os.open
        for swapped in ('b', 'out'):
            with self.subTest(swapped=swapped):
                self.setUp()
                target, inodes = self.elsewhere()
                folder = Path(self.rig.folder('lane1', 'b', 'out'))
                victim = folder if swapped == 'out' else folder.parent
                self.watcher.add('lane1', str(folder), 'DONE-a')

                def swap(path, *args, **more):
                    fd = real(path, *args, **more)
                    if os.path.basename(str(path)) == swapped and not victim.is_symlink():
                        os.rename(victim, self.rig.base / ('moved-' + swapped))
                        os.symlink(target, victim)
                    return fd
                with mock.patch.object(os, 'open', swap), recorded_looks() as looks:
                    self.watcher.run_pass()
                self.assertTrue(victim.is_symlink())
                self.assertEqual([], [l for l in self.rig.lines if ' FIRED ' in l])
                self.assertEqual(set(), looks & inodes)

    @NEEDS_PROC
    def test_the_own_users_markers_are_judged_as_a_lanes_are(self):
        makes = {'missing': lambda path: None, 'file': lambda path: Path(path).touch(), 'folder': os.mkdir,
                 'fifo': os.mkfifo, 'link': lambda path: os.symlink(os.path.join(self.folder, 'DONE-a'), path)}
        for name, make in makes.items():
            with self.subTest(name=name):
                self.setUp()
                folder = self.rig.folder('lane1', 'b', 'c', 'd')
                marker = os.path.join(folder, 'BLOCKED-b')
                make(marker)
                self.watcher.add('lane1', folder, 'DONE-b', ['BLOCKED-b'])
                self.check_pass({'missing': [], 'file': ['FIRED blocked lane1 %s' % marker]}.get(
                    name, ['REFUSED refused-not-regular lane1 %s' % folder]), left=1 if name == 'missing' else 0)

    @NEEDS_PROC
    def test_the_own_users_mtime_is_in_the_line(self):
        os.utime(os.path.join(self.folder, 'DONE-a'), (1_700_000_000, 1_700_000_000))
        self.watcher.add('lane1', self.folder, 'DONE-a')
        self.check_pass(['FIRED done lane1 %s/DONE-a' % self.folder])
        self.assertTrue(self.rig.lines[0].endswith(' mtime=1700000000'), self.rig.lines[0])

    @NEEDS_PROC
    def test_a_folder_that_is_not_there_yet_is_no_evidence_until_the_ttl(self):
        folder = os.path.join(self.root, 'later', 'out')
        self.watcher.add('lane1', folder, 'DONE-a', ttl_hours=1)
        self.check_pass([], left=1)
        self.rig.now[0] += HOUR
        self.check_pass(['STALE lane1 %s' % folder + ' ' + self.watcher.watches()[0]['id']])

    @NEEDS_PROC
    def test_an_own_lookup_that_fails_is_no_evidence(self):
        self.watcher.add('lane1', self.folder, 'DONE-a')
        for name, last in (('open', 'a'), ('stat', 'DONE-a')):
            for number, errors in ((errno.EACCES, 0), (errno.EIO, 1), (errno.EMFILE, 1)):
                with self.subTest(name=name, number=errno.errorcode[number]):
                    real = getattr(os, name)

                    def failing(path, *args, **more):
                        if os.path.basename(str(path)) == last:
                            raise OSError(number, os.strerror(number))
                        return real(path, *args, **more)
                    with mock.patch.object(os, name, failing):
                        self.check_pass([], errors=errors, left=1)
        self.check_pass(['FIRED done lane1 %s/DONE-a' % self.folder])

    @NEEDS_PROC
    def test_an_mtime_before_1970_voids_only_its_own_watch(self):
        other = self.rig.folder('lane1', 'b')
        self.rig.touch(os.path.join(other, 'DONE-b'))
        os.utime(os.path.join(self.folder, 'DONE-a'), (-5, -5))
        self.watcher.add('lane1', self.folder, 'DONE-a')
        self.watcher.add('lane1', other, 'DONE-b')
        self.check_pass(['FIRED done lane1 %s/DONE-b' % other], errors=1, left=1)


@NEEDS_POSIX
class OwnLookTests(unittest.TestCase):
    """C-R754-40 to -42, A-R754-40 to -42: the own user's look is made in a child, for a bounded time, on one mount."""

    HANG = 3  # what a fake hung look takes; the limit in these tests is far below it

    def setUp(self):
        needs_program(self)
        self.rig = Rig(self, users=['lane1', 'lane2'])
        self.root = self.rig.roots['lane1']
        self.watcher = self.rig.watcher(own_user='lane1', call_timeout=0.3)
        self.folder = self.rig.folder('lane1', 'a')
        self.rig.touch(os.path.join(self.folder, 'DONE-a'))

    def add(self, folder=None, done='DONE-a', user='lane1'):
        """Registered with the usual limit, whatever the test's own is."""
        limit, self.watcher.call_timeout = self.watcher.call_timeout, 15
        try:
            return accepted(self, lambda: self.watcher.add(user, folder or self.folder, done))
        finally:
            self.watcher.call_timeout = limit

    def run_pass(self):
        """A pass; if it crashes, that is an assertion failure and never an error."""
        try:
            self.watcher.run_pass()
        except Exception as error:
            self.fail('the pass crashed: %r' % error)

    def hang(self, *_):
        time.sleep(self.HANG)
        return None, None

    def check_no_evidence(self, children=1):
        """One pass: nothing of the own user fires, is refused or is dropped; one error; nobody left behind."""
        del self.rig.lines[:]
        started = time.monotonic()
        with recorded_forks() as pids:
            self.run_pass()
        self.assertLess(time.monotonic() - started, self.HANG - 1)
        self.assertEqual([], [l for l in self.rig.lines if ' lane1 ' in l])
        line = last_pass(self.rig.lines)
        self.assertEqual(('0', '1'), (field(line, 'refused'), field(line, 'errors')))
        self.assertTrue([w for w in self.watcher.watches() if w['user'] == 'lane1'])
        self.assertEqual(children, len(pids))
        return pids

    @NEEDS_PROC
    def test_a_look_that_hangs_ends_at_the_limit_and_is_not_repeated_in_the_pass(self):
        self.add()
        self.add(self.rig.folder('lane1', 'b'), 'DONE-b')
        with mock.patch.object(self.watcher, 'look', self.hang):
            [pid] = self.check_no_evidence()
        self.assertRaises(ChildProcessError, os.waitpid, pid, os.WNOHANG)
        self.assertEqual(2, len(self.watcher.watches()))
        self.watcher.call_timeout = 15
        self.run_pass()
        self.assertEqual(('1', '0'), tuple(field(last_pass(self.rig.lines), n) for n in ('fired', 'errors')))

    @NEEDS_PROC
    def test_a_system_call_that_hangs_ends_at_the_limit(self):
        for name, last in (('open', 'work'), ('open', 'a'), ('stat', 'DONE-a')):
            with self.subTest(name=name, last=last):
                self.setUp()
                self.add()
                real = getattr(os, name)

                def hanging(path, *args, **more):
                    if os.path.basename(str(path)) == last:
                        time.sleep(self.HANG)
                    return real(path, *args, **more)
                with mock.patch.object(os, name, hanging):
                    self.check_no_evidence()

    @NEEDS_PROC
    def test_a_hung_look_holds_up_no_lane_user(self):
        self.add()
        other = self.rig.folder('lane2', 'b')
        self.rig.touch(os.path.join(other, 'DONE-b'))
        self.add(other, 'DONE-b', 'lane2')
        self.watcher.call_timeout = 1
        with mock.patch.object(self.watcher, 'look', self.hang):
            self.check_no_evidence()
        self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done lane2 ' in l]))

    def test_the_limit_is_the_one_of_a_stat_call(self):
        self.assertEqual(15, donewatch.CALL_TIMEOUT)
        self.assertEqual(15, self.rig.watcher().call_timeout)

    @NEEDS_PROC
    def test_a_look_that_cannot_be_killed_keeps_no_lock_and_gets_no_second_child(self):
        self.add()
        with mock.patch.object(self.watcher, 'look', self.hang), mock.patch.object(os, 'kill') as kill:
            with self.watcher.run_lock():
                pids = self.check_no_evidence()
            self.addCleanup(lambda: [(os.kill(p, signal.SIGKILL), os.waitpid(p, 0)) for p in pids if is_child(p)])
            self.assertEqual([mock.call(pids[0], signal.SIGKILL)], kill.call_args_list)
            self.assertTrue(is_child(pids[0]))

            def again():
                with self.watcher.run_lock():
                    pass
            accepted(self, again)  # the child did not keep the lock it was born with
            self.check_no_evidence(children=0)
            self.assertTrue(is_child(pids[0]))
        os.kill(pids[0], signal.SIGKILL)
        for _ in range(200):
            time.sleep(0.01)
            if os.waitid(os.P_PID, pids[0], os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
        self.watcher.call_timeout = 15
        self.run_pass()
        self.assertEqual(('1', '0'), tuple(field(last_pass(self.rig.lines), n) for n in ('fired', 'errors')))

    @NEEDS_PROC
    def test_an_answer_that_is_not_whole_and_valid_is_no_evidence(self):
        good = b'seen 41ed:1700000000 41ed:1700000000 81a4:1700000000\n'
        bad = {'nothing': b'', 'cut': good[:-1], 'too few lines': b'\n', 'too many lines': good + good,
               'an empty line more': good + b'\n', 'a field missing': good.replace(b' 81a4:1700000000', b''),
               'a field too many': good.replace(b'\n', b' -\n'), 'no root': good.replace(b'41ed:1700000000', b'-', 1),
               'an unknown word': b'fired\n', 'an unknown reason': b'refused-because\n', 'not ASCII': b'\xff\xfe\n',
               'a negative mtime': good.replace(b'81a4:', b'81a4:-'), 'no mode': good.replace(b'81a4:', b':'),
               'an mtime past 64 bits': good.replace(b'81a4:1700000000', b'81a4:9223372036854775808'),
               'no such type': good.replace(b'81a4', b'1a4'), 'a mode too wide': good.replace(b'81a4', b'181a4'),
               'a refusal and more': b'refused-not-directory now\n', 'a flood': b'x' * (donewatch.OUTPUT_LIMIT + 1),
               'a good start of a flood': good + b'x' * donewatch.OUTPUT_LIMIT}
        for name, output in bad.items():
            with self.subTest(name=name):
                self.setUp()
                self.add()
                self.watcher.call_timeout = 2
                with mock.patch.object(self.watcher, 'answer', lambda _: output, create=True):
                    self.check_no_evidence()
        self.setUp()
        self.add()
        self.watcher.call_timeout = 2
        with mock.patch.object(self.watcher, 'answer', lambda _: good, create=True):
            self.run_pass()
        self.assertIn(' FIRED done lane1 ', self.rig.lines[-2])
        self.assertTrue(self.rig.lines[-2].endswith(' mtime=1700000000'))

    @NEEDS_PROC
    def test_a_child_that_crashes_is_no_evidence(self):
        self.add()
        self.watcher.call_timeout = 2
        real_exit, me = os._exit, os.getpid()

        def die(how):
            def look(_):
                if os.getpid() == me:
                    self.fail('the look is made in this process')
                return how()
            return look

        def crash():
            raise RuntimeError('crashed')
        for name, how in (('raises', crash), ('exits', lambda: real_exit(0)),
                          ('is killed', lambda: os.kill(os.getpid(), signal.SIGKILL)),
                          ('asks to stop', lambda: sys.exit(0))):
            with self.subTest(name=name):
                with mock.patch.object(self.watcher, 'look', die(how)):
                    self.check_no_evidence()
        with mock.patch.object(os, '_exit', lambda _: real_exit(7)):  # a whole answer, and then a bad end
            self.check_no_evidence()

    @NEEDS_PROC
    def test_an_exit_status_that_is_not_confirmed_is_no_evidence(self):
        real_exit, real_wait = os._exit, os.waitpid
        bad_end = mock.patch.object(os, '_exit', lambda _: real_exit(7))

        def lost(pid, options):  # it is reaped, and its status is gone
            if real_wait(pid, options)[0]:
                raise ChildProcessError(errno.ECHILD, 'No child processes')
            return 0, 0
        cases = {'ignored': (ignored_sigchld(), bad_end), 'lost': (mock.patch.object(os, 'waitpid', lost),),
                 'cannot be reset': (ignored_sigchld(), mock.patch.object(signal, 'signal', side_effect=ValueError))}
        for name, changes in cases.items():
            with self.subTest(name=name), contextlib.ExitStack() as stack:
                self.setUp()
                self.add()
                self.watcher.call_timeout = 2
                for change in changes:
                    stack.enter_context(change)
                # Where the signal cannot be reset, no child is made: its status could not be confirmed.
                self.check_no_evidence(children=0 if name == 'cannot be reset' else 1)

    @NEEDS_PROC
    def test_an_ignored_sigchld_changes_nothing_for_a_good_look(self):
        with ignored_sigchld():
            self.add()
            self.watcher.call_timeout = 15
            self.run_pass()
            self.assertIs(signal.SIG_IGN, signal.getsignal(signal.SIGCHLD))
        self.assertEqual(('1', '0'), tuple(field(last_pass(self.rig.lines), n) for n in ('fired', 'errors')))

    def broken_pipe_ends(self):
        """The ways in which this process's side of the pipe can fail, by name."""
        me, real_fdopen, real_close = os.getpid(), os.fdopen, os.close
        fcntl = __import__('fcntl')

        def is_end(fd, access):
            return os.getpid() == me and stat.S_ISFIFO(os.fstat(fd).st_mode) and \
                fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == access

        def fdopen(fd, *args, **more):
            if is_end(fd, os.O_RDONLY):
                raise OSError(errno.ENOMEM, 'fdopen')
            return real_fdopen(fd, *args, **more)

        def close(fd):
            mine = is_end(fd, os.O_WRONLY)
            real_close(fd)  # as on Linux: the number is free, whatever close() reports
            if mine:
                raise OSError(errno.EIO, 'close')

        def collect(error):
            return mock.patch.object(donewatch.Runner, 'collect', staticmethod(mock.Mock(side_effect=error)))

        def selector(error):
            names = ('DefaultSelector', 'PollSelector')  # whichever the program takes
            return mock.patch.multiple(donewatch.selectors, **{n: mock.Mock(side_effect=error) for n in names})
        return {'no selector': selector(OSError(errno.EMFILE, '')), 'a selector that breaks': selector(ValueError),
                'fdopen': mock.patch.object(os, 'fdopen', fdopen), 'close': mock.patch.object(os, 'close', close),
                'collect': collect(OSError(errno.EIO, 'read')),
                'collect breaks': collect(RuntimeError('collect'))}

    def lane_answer(self, folder):
        """A runner that starts nothing, so a fault made here cannot hit it; DONE-b is there."""
        lane = ('41ed 1700000000 %s\n41ed 1700000000 %s\n81a4 1700000000 %s/DONE-b\n'
                % (self.rig.roots['lane2'], folder, folder)).encode('ascii')
        return lambda argv, timeout: (0, lane)

    @NEEDS_PROC
    def test_a_pipe_that_fails_in_this_process_is_no_evidence_and_the_pass_goes_on(self):
        for name in self.broken_pipe_ends():
            with self.subTest(name=name):
                self.setUp()
                self.add()
                other = self.rig.folder('lane2', 'b')
                self.add(other, 'DONE-b', 'lane2')
                self.watcher.call_timeout = 2
                self.watcher.runner = self.lane_answer(other)
                before = open_fds()
                try:
                    with self.broken_pipe_ends()[name]:
                        [pid] = self.check_no_evidence()
                finally:
                    left = sorted(open_fds() - before)
                    for fd in left:
                        os.close(fd)
                self.assertEqual([], left)
                self.assertRaises(ChildProcessError, os.waitpid, pid, os.WNOHANG)
                self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done lane2 ' in l]))
                self.assertEqual(['lane1'], [w['user'] for w in self.watcher.watches()])

    def test_a_pipe_that_fails_leaves_nothing_open(self):
        for name in self.broken_pipe_ends():
            with self.subTest(name=name):
                before, answer = open_fds(), None
                with self.broken_pipe_ends()[name], recorded_forks() as pids:
                    try:
                        answer = donewatch.Child()(lambda: b'x\n', 5)
                    except Exception as error:
                        answer = error
                left = sorted(open_fds() - before)
                for fd in left:
                    os.close(fd)
                self.assertEqual(([], None), (left, answer))
                self.assertEqual([False], [is_child(pid) for pid in pids])

    def test_an_interrupt_still_stops_the_program_and_leaves_nothing(self):
        before = open_fds()
        with mock.patch.object(donewatch.Runner, 'collect', staticmethod(mock.Mock(side_effect=KeyboardInterrupt))), \
                recorded_forks() as pids:
            with self.assertRaises(KeyboardInterrupt):
                donewatch.Child()(lambda: time.sleep(self.HANG), 5)
        self.assertEqual(before, open_fds())
        self.assertRaises(ChildProcessError, os.waitpid, pids[0], os.WNOHANG)

    def test_a_child_that_is_interrupted_at_its_start_never_acts_as_the_parent(self):
        me, mark, answer = os.getpid(), self.rig.base / 'mark', None
        with mock.patch.object(donewatch.Child, 'run', side_effect=KeyboardInterrupt):
            try:
                answer = donewatch.Child()(lambda: b'x\n', 5)
            finally:
                if os.getpid() != me:  # the child came back into its parent's code: it must not run on in here
                    mark.touch()
                    os._exit(0)
        self.assertFalse(mark.exists())
        self.assertIsNone(answer)

    @in_fresh_interpreter
    def test_an_interrupt_in_a_transition_waits_until_its_result_has_an_owner(self):
        windows = {'the swap': (signal, 'signal', swap(signal.SIG_DFL)),
                   'the swap back': (signal, 'signal', swap(signal.SIG_IGN)),
                   'the pipe': (os, 'pipe', lambda: True), 'the fork': (os, 'fork', lambda: True),
                   'the close of the writer': (os, 'close', pipe_end(os.O_WRONLY)),
                   'the close of the reader': (os, 'close', pipe_end(os.O_RDONLY))}
        for name in INTERRUPTS:
            for window, (owner, call, when) in windows.items():
                with self.subTest(name=name, window=window):
                    number, notes, before, mask = getattr(signal, name), [], open_fds(), blocked()
                    with ignored_sigchld(), stopping(number), recorded_forks() as pids:
                        with signal_after(owner, call, when, number, notes):
                            stopped = raised(lambda: donewatch.Child()(lambda: b'x\n', 5))
                        disposition = signal.getsignal(signal.SIGCHLD)
                        orphans = self.ended(pids)
                    left = self.closed(open_fds() - before)
                    self.assertEqual((Stopped, signal.SIG_IGN, [], [], mask),
                                     (stopped, disposition, orphans, left, blocked()))
                    self.assertEqual([True], notes, 'the transition was not masked')

    @in_fresh_interpreter
    def test_an_interrupt_at_any_line_of_the_look_leaves_nothing(self):
        sweep, mask = Sweep(donewatch.Child.__call__.__code__.co_filename, selectors.__file__), blocked()
        gc.disable()  # what is left open must not be closed by a collection that happens to come in time
        self.addCleanup(gc.enable)
        while True:
            before = open_fds()
            with ignored_sigchld(), stopping(signal.SIGINT), recorded_forks() as pids:
                stopped = raised(lambda: sweep.run(lambda: donewatch.Child()(lambda: b'x\n', 5)))
                disposition = signal.getsignal(signal.SIGCHLD)
                orphans = self.ended(pids)
            left = self.closed(open_fds() - before)
            if not sweep.at:
                break
            self.assertEqual((Stopped, signal.SIG_IGN, [], [], mask),
                             (stopped, disposition, orphans, left, blocked()), 'at ' + sweep.at)
        self.assertGreater(len(sweep.places), 30)

    @in_fresh_interpreter
    def test_an_interrupt_that_keeps_the_mask_off_does_not_leave_the_cleanup_without_it(self):
        real, me, taken, notes, before, mask = signal.pthread_sigmask, os.getpid(), [], [], open_fds(), blocked()

        def masking(how, signals):
            if how == signal.SIG_BLOCK and signals and os.getpid() == me:
                taken.append(1)
                if len(taken) == 2:  # the first one was for the start; this one is for the cleanup
                    os.kill(me, signal.SIGINT)
            return real(how, signals)
        with stopping(signal.SIGINT), recorded_forks() as pids, mock.patch.object(signal, 'pthread_sigmask', masking), \
                signal_after(os, 'close', pipe_end(os.O_RDONLY), signal.SIGINT, notes):  # and a second interrupt
            stopped = raised(lambda: donewatch.Child()(lambda: b'x\n', 5))
        orphans, left = self.ended(pids), self.closed(open_fds() - before)
        self.assertEqual((Stopped, [], [], mask), (stopped, orphans, left, blocked()))
        self.assertEqual([True], notes, 'the cleanup was not masked')

    @in_fresh_interpreter
    def test_one_more_interrupt_at_any_line_waits_until_the_cleanup_is_done(self):
        """C-R754-70: an interrupt at each line from the wait of the look to the end, after one that came before it.

        That one comes while the look waits; or it comes when the look has failed, just before the mask would be set
        for the cleanup, and so keeps it off: then nothing but a mask that was never lifted helps against the next.
        """
        real, me, mask = donewatch.Runner.collect, os.getpid(), blocked()

        def silent():  # its end of the pipe is closed, and it does not end
            os.closerange(3, 64)
            time.sleep(self.HANG * 3)

        def check(work, fails):
            sweep = Sweep(donewatch.guarded.__code__.co_filename)
            while True:
                first, ends, before, child = [], [], open_fds(), donewatch.Child()

                def collect(*args):
                    frame = sys._getframe()
                    while frame.f_code.co_name != 'launch':
                        frame = frame.f_back
                    ends.append(frame.f_locals['ends'])  # the look's own list of what it still has to close
                    output = real(*args) if work is silent else None
                    first.append(1)
                    if fails:
                        raise OSError(errno.EIO, 'read')
                    os.kill(me, signal.SIGINT)
                    return output if work is silent else real(*args)

                def keep_off(_):
                    if fails and len(first) == 1:
                        first.append(1)
                        os.kill(me, signal.SIGINT)
                with ignored_sigchld(), ctrl_c(), recorded_forks() as pids:
                    with mock.patch.object(donewatch.Runner, 'collect', staticmethod(collect)), mask_calls(keep_off):
                        started = time.monotonic()
                        stopped = raised(lambda: sweep.run(lambda: child(work, self.HANG * 2), lambda _: first))
                        prompt = time.monotonic() - started < self.HANG
                    disposition, tracked = signal.getsignal(signal.SIGCHLD), [child.left] + ends[0]
                    unreaped = [pid for pid in pids if not is_reaped(pid)]
                    self.ended(pids)
                left = self.closed(open_fds() - before)
                if not sweep.at:
                    break
                where = 'the next interrupt at ' + sweep.at
                self.assertEqual((KeyboardInterrupt, [], [], [None], signal.SIG_IGN, mask, 1),
                                 (stopped, unreaped, left, tracked, disposition, blocked(), len(pids)), where)
                self.assertTrue(prompt, 'the first interrupt did not end the wait')
            self.assertGreater(len(sweep.places), 30)
            self.assertLessEqual({'guarded', 'unblock', 'kill', 'bury', 'close', 'close_all'}, sweep.names)

        def hang():
            time.sleep(self.HANG * 3)
        for name, work, fails in (('while it waits for the answer', hang, False),
                                  ('while it waits for the end of the child', silent, False),
                                  ('before the mask, after a look that failed', hang, True)):
            with self.subTest(first=name):
                check(work, fails)

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_a_mask_that_fails_in_the_cleanup_is_one_error_and_loses_no_interrupt(self):
        real, me, mask, notes = donewatch.Runner.collect, os.getpid(), blocked(), []
        with self.subTest(name='no interrupt'):
            self.add()
            self.watcher.call_timeout, before = 2, open_fds()
            with mask_calls(only_the_first):
                [pid] = self.check_no_evidence()
            self.assertEqual((True, None, [], mask),
                             (is_reaped(pid), self.watcher.child.left, self.closed(open_fds() - before), blocked()))

        def collect(*args):
            os.kill(me, signal.SIGINT)
            return real(*args)
        with self.subTest(name='Ctrl-C'):
            child, before = donewatch.Child(), open_fds()
            with ctrl_c(), recorded_forks() as pids, mask_calls(only_the_first), \
                    mock.patch.object(donewatch.Runner, 'collect', staticmethod(collect)), \
                    signal_after(os, 'close', pipe_end(os.O_RDONLY), signal.SIGINT, notes):  # and a second one
                stopped = raised(lambda: child(lambda: time.sleep(self.HANG), 2))
            unreaped = [pid for pid in pids if not is_reaped(pid)]
            self.ended(pids)
            self.assertEqual((KeyboardInterrupt, [], None, [], mask),
                             (stopped, unreaped, child.left, self.closed(open_fds() - before), blocked()))
            self.assertEqual([True], notes, 'the cleanup was not masked')

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_a_look_waits_masked_and_ends_only_for_a_signal_that_would_be_delivered(self):
        real, me = donewatch.Runner.collect, os.getpid()
        for name in INTERRUPTS:
            for how in ('delivered', 'ignored', 'blocked by the caller'):
                with self.subTest(name=name, how=how), contextlib.ExitStack() as stack:
                    number, masks, answers, stops = getattr(signal, name), [], [], how == 'delivered'
                    stack.enter_context(stopping(number))
                    if how == 'ignored':  # as under nohup; blocked, it is pending all the same
                        signal.signal(number, signal.SIG_IGN)
                    elif not stops:
                        signal.pthread_sigmask(signal.SIG_BLOCK, [number])
                        stack.callback(signal.pthread_sigmask, signal.SIG_UNBLOCK, [number])
                        stack.callback(lambda: number in signal.sigpending() and signal.sigwait([number]))

                    def collect(*args):
                        masks.append([n for n in INTERRUPTS if getattr(signal, n) in blocked()])
                        return real(*args)

                    def work():
                        os.kill(me, number)  # while the other side waits for the answer
                        time.sleep(self.HANG * 3 if stops else 0.4)
                        return b'x\n'
                    started = time.monotonic()
                    with mock.patch.object(donewatch.Runner, 'collect', staticmethod(collect)):
                        stopped = raised(lambda: answers.append(donewatch.Child()(work, self.HANG * 2)))
                    took = time.monotonic() - started
                    self.assertEqual((Stopped, []) if stops else (None, [b'x\n']), (stopped, answers))
                    self.assertLess(took, self.HANG, 'the signal did not end the wait')
                    self.assertEqual([list(INTERRUPTS)], masks, 'an interrupt could come between any two steps')
                    self.assertEqual(how == 'blocked by the caller', number in signal.sigpending())

    @NEEDS_PROC
    @in_fresh_interpreter
    def test_a_signal_is_never_delivered_in_the_child(self):
        me, real_fork, real_exit = os.getpid(), os.fork, os._exit
        for name in INTERRUPTS:
            with self.subTest(name=name):
                number, answer = getattr(signal, name), None
                escaped, end = self.rig.base / ('escaped-' + name), self.rig.base / ('end-' + name)

                def fork():
                    pid = real_fork()
                    if pid == 0:
                        os.kill(os.getpid(), number)  # before anybody could store what fork() returned
                    return pid

                def last(code):
                    end.write_text(' '.join(n for n in INTERRUPTS if getattr(signal, n) in blocked()))
                    real_exit(code)
                with stopping(number), mock.patch.multiple(os, fork=fork, _exit=last):
                    try:
                        answer = donewatch.Child()(lambda: b'%d' % (number in signal.sigpending()), 5)
                    except Stopped:
                        pass
                    finally:
                        if os.getpid() != me:  # the child came back into its parent's code
                            escaped.touch()
                            real_exit(0)
                self.assertFalse(escaped.exists(), 'the child ran on as its parent')
                self.assertEqual(b'1', answer)
                self.assertEqual(' '.join(INTERRUPTS), end.read_text())

    @NEEDS_PROC
    def test_without_the_mask_there_is_no_look_and_one_error(self):
        other = self.rig.folder('lane2', 'b')
        self.rig.touch(os.path.join(other, 'DONE-b'))
        for name in ('it fails', 'it is missing'):
            with self.subTest(name=name):
                self.add()
                self.add(other, 'DONE-b', 'lane2')
                self.watcher.call_timeout = 15
                with mock.patch.dict(signal.__dict__):
                    if name == 'it fails':
                        signal.pthread_sigmask = mock.Mock(side_effect=ValueError)
                    else:
                        del signal.pthread_sigmask
                    self.check_no_evidence(children=0)
                    self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done lane2 ' in l]))
                    with self.assertRaisesRegex(donewatch.Refused, 'could not be looked at'):
                        self.watcher.add('lane1', self.folder, 'DONE-a')

    @in_fresh_interpreter
    def test_what_an_interrupted_look_held_is_freed_at_once(self):
        class Held:
            pass
        gone, notes, when = [], [], pipe_end(os.O_WRONLY)

        def collect(*_):
            held = Held()  # as a selector that was just made
            weakref.finalize(held, gone.append, 1)
            raise Stopped
        gc.disable()  # it must not take a collection
        self.addCleanup(gc.enable)
        with mock.patch.object(donewatch.Runner, 'collect', collect), stopping(signal.SIGINT):
            self.assertIs(Stopped, raised(lambda: donewatch.Child()(lambda: b'x\n', 5)))
            self.assertEqual([1], gone)
            with signal_after(os, 'close', when, signal.SIGINT, notes):
                self.assertIs(Stopped, raised(lambda: donewatch.Child()(lambda: b'x\n', 5)))
        self.assertEqual([True], notes)

    def ended(self, pids):
        """Those that were still children of this process; now they are not."""
        found = [pid for pid in pids if is_child(pid)]
        for pid in found:
            with contextlib.suppress(ProcessLookupError, ChildProcessError):  # it may end by itself meanwhile
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        return found

    def closed(self, fds):
        """The same, sorted; now they are closed."""
        for fd in fds:
            os.close(fd)
        return sorted(fds)

    def test_a_descriptor_is_closed_once_even_if_that_fails_and_its_number_is_reused(self):
        real, me = os.close, os.getpid()
        for access, name in ((os.O_WRONLY, 'the writer'), (os.O_RDONLY, 'the reader')):
            with self.subTest(name=name):
                before, reused, picks = open_fds(), [], pipe_end(access)

                def close(fd):
                    mine = not reused and os.getpid() == me and picks(fd)
                    real(fd)
                    if mine:  # freed; and before anything else runs, somebody else is given the number
                        spare = os.open(str(self.rig.config_path), os.O_RDONLY)
                        if spare != fd:
                            os.dup2(spare, fd)
                            real(spare)
                        reused.append(fd)
                        raise OSError(errno.EIO, 'close')
                with mock.patch.object(os, 'close', close), recorded_forks() as pids:
                    answer = donewatch.Child()(lambda: b'x\n', 5)
                orphans, left = self.ended(pids), self.closed(open_fds() - before)
                self.assertEqual((None, []), (answer, orphans))
                self.assertEqual(1, len(reused))
                self.assertEqual(reused, left, 'the file that got the number was closed')

    def failing_cleanups(self):
        """What can break while a look is ended, by name: patches, each with a way for the look itself to fail."""
        me, real_close, reader = os.getpid(), os.close, pipe_end(os.O_RDONLY)
        collect = mock.patch.object(donewatch.Runner, 'collect', staticmethod(mock.Mock(side_effect=OSError)))

        def close(fd):
            mine = os.getpid() == me and reader(fd)
            real_close(fd)
            if mine:
                raise RuntimeError('close')
        hang, error = mock.patch.object(self.watcher, 'look', self.hang), OSError(errno.EIO, 'wait')
        return {'the wait': (hang, collect, mock.patch.object(os, 'waitpid', side_effect=error)),
                'the wait breaks': (hang, collect, mock.patch.object(os, 'waitpid', side_effect=RuntimeError)),
                'the kill breaks': (hang, collect, mock.patch.object(os, 'kill', side_effect=RuntimeError)),
                'a close breaks': (hang, self.broken_pipe_ends()['fdopen'], mock.patch.object(os, 'close', close))}

    @NEEDS_PROC
    def test_a_cleanup_that_fails_is_one_error_and_the_rest_of_it_is_still_done(self):
        for name in self.failing_cleanups():
            with self.subTest(name=name), contextlib.ExitStack() as stack:
                self.setUp()
                other = self.rig.folder('lane2', 'b')
                self.add()
                self.add(other, 'DONE-b', 'lane2')
                self.watcher.runner = self.lane_answer(other)
                self.watcher.call_timeout, before = 2, open_fds()
                with contextlib.ExitStack() as faults, recorded_forks() as pids:
                    stack.callback(lambda: self.closed(open_fds() - before))
                    stack.callback(self.ended, pids)
                    for fault in self.failing_cleanups()[name]:
                        faults.enter_context(fault)
                    self.check_no_evidence()
                self.assertEqual(1, len([l for l in self.rig.lines if ' FIRED done lane2 ' in l]))
                self.assertEqual([], sorted(open_fds() - before))
                [pid] = pids
                if name == 'a close breaks':
                    self.assertFalse(is_child(pid), 'the child was not ended')
                    continue
                self.assertEqual(pid, self.watcher.child.left)  # nobody saw its end, so it is not forgotten
                if name == 'the kill breaks':
                    self.assertTrue(is_child(pid))
                    os.kill(pid, signal.SIGKILL)
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
                with mock.patch.object(os, 'waitpid', side_effect=OSError(errno.EIO, 'wait')):
                    self.check_no_evidence(children=0)  # the look before the next child fails: one error, no crash
                self.assertEqual(pid, self.watcher.child.left)
                self.watcher.call_timeout = 15
                self.run_pass()
                self.assertEqual(('1', '0'), tuple(field(last_pass(self.rig.lines), n) for n in ('fired', 'errors')))

        real, reaped = os.waitpid, []

        def once(pid, options):
            if reaped:
                raise OSError(errno.EIO, 'wait')
            found = real(pid, options)
            reaped.extend(found[:1] if found[0] else ())
            return found
        with mock.patch.object(os, 'waitpid', once), mock.patch.object(os, 'kill') as kill:
            self.assertEqual(b'x\n', donewatch.Child()(lambda: b'x\n', 5))
        kill.assert_not_called()  # a number that was reaped may be another process's by now

    @NEEDS_PROC
    def test_an_interrupt_is_not_lost_when_the_cleanup_fails_too(self):
        started, ended, error = time.monotonic(), [], OSError(errno.EIO, 'wait')
        with mock.patch.object(donewatch.Runner, 'collect', staticmethod(mock.Mock(side_effect=KeyboardInterrupt))), \
                recorded_forks() as pids:
            with mock.patch.object(os, 'waitpid', side_effect=error):
                stopped = raised(lambda: donewatch.Child()(lambda: time.sleep(self.HANG), 5))
            for pid in pids:
                ended.append(os.WTERMSIG(os.waitpid(pid, 0)[1]))
        self.assertIs(KeyboardInterrupt, stopped)
        self.assertEqual([signal.SIGKILL], ended)
        self.assertLess(time.monotonic() - started, self.HANG - 1)

    @NEEDS_PROC
    def test_the_pipe_never_takes_the_place_of_a_standard_stream(self):
        code = '''if True:
            import json, os, sys
            sys.path.insert(0, sys.argv[1])
            import donewatch
            for fd in json.loads(sys.argv[3]):
                os.close(fd)
            def held():
                names = {}
                for name in os.listdir('/proc/self/fd'):
                    try:
                        names[name] = os.readlink('/proc/self/fd/' + name).split(':')[0]
                    except OSError:
                        pass
                return json.dumps(names).encode()
            answer = donewatch.Child()(held, 10)
            with open(sys.argv[2], 'wb') as handle:
                handle.write(answer or b'{}')
        '''
        null = os.devnull
        for closed in ([0, 1], [0, 2], [1, 2]):  # os.pipe() then gives its writer the second of these numbers
            with self.subTest(closed=closed):
                notes = self.rig.base / 'held.json'
                argv = [sys.executable, '-B', '-c', code, str(PROGRAM.parent), str(notes), json.dumps(closed)]
                subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60)
                self.assertEqual({'0': null, '1': null, '2': null, '3': 'pipe'},
                                 json.loads(notes.read_text(encoding='utf-8')))

    @NEEDS_PROC
    def test_a_child_that_cannot_close_an_inherited_file_does_not_look(self):
        self.add()
        self.watcher.call_timeout = 15
        real_close, real_open, me, setup = os.close, os.open, os.getpid(), self.rig.base / 'setup'

        def close(fd):
            real_close(fd)
            if os.getpid() != me and fd == lock:
                raise OSError(errno.EIO, 'close')

        def opened(path, *args, **more):
            if os.getpid() != me and path == os.devnull:
                setup.touch()
            return real_open(path, *args, **more)
        lock = real_open(str(self.rig.config_path), os.O_RDONLY)
        try:
            with mock.patch.multiple(os, close=close, open=opened):
                self.check_no_evidence()
        finally:
            real_close(lock)
        self.assertFalse(setup.exists(), 'it went on to its setup')

    @NEEDS_PROC
    def test_the_size_of_an_answer_is_bounded(self):
        self.assertTrue(hasattr(donewatch, 'Child'), 'Child is absent')
        limit = donewatch.OUTPUT_LIMIT
        self.assertEqual(limit, len(donewatch.Child()(lambda: b'x' * limit, 10) or b''))
        self.assertIsNone(donewatch.Child()(lambda: b'x' * (limit + 1), 10))

    @NEEDS_PROC
    def test_a_child_that_cannot_be_made_is_no_evidence(self):
        self.add()
        with mock.patch.object(os, 'fork', side_effect=BlockingIOError(errno.EAGAIN, 'no more processes')):
            before = len(open_fds())
            self.check_no_evidence(children=0)
            self.assertEqual(before, len(open_fds()))

    @NEEDS_PROC
    def test_the_child_keeps_none_of_this_programs_files(self):
        self.add()
        self.watcher.call_timeout = 15
        notes = self.rig.base / 'notes'
        real, me = self.watcher.look, os.getpid()

        def look(watch):
            if os.getpid() != me:
                held = [os.readlink('/dev/fd/' + n) for n in os.listdir('/dev/fd') if os.path.islink('/dev/fd/' + n)]
                notes.write_text(json.dumps(held), encoding='utf-8')
            return real(watch)
        if not os.path.islink('/dev/fd/0'):
            self.skipTest('this system does not name what a descriptor leads to')

        import resource  # not at module level: it is POSIX-only
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        for lowered in (False, True):
            with self.subTest(lowered=lowered):
                notes.unlink(missing_ok=True)
                with self.watcher.run_lock(), mock.patch.object(self.watcher, 'look', look):
                    high = -1
                    if lowered:  # a copy of the lock, far above the limit that holds when the child is made
                        if hard != resource.RLIM_INFINITY and hard < 8192:
                            self.skipTest('the hard limit on descriptors is too low for this')
                        high = 66000 if hard == resource.RLIM_INFINITY else min(66000, hard - 1)
                        resource.setrlimit(resource.RLIMIT_NOFILE, (high + 1, hard))
                    try:
                        if lowered:
                            with open(self.rig.home / 'donewatch.run.lock', 'rb') as lock:
                                os.dup2(lock.fileno(), high)
                            resource.setrlimit(resource.RLIMIT_NOFILE, (4096, hard))
                        self.run_pass()
                    finally:
                        if high in open_fds():
                            os.close(high)
                        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
                self.add()
                self.assertTrue(notes.exists(), 'no child looked')
                held = json.loads(notes.read_text(encoding='utf-8'))
                self.assertEqual([], [name for name in held if name.startswith(str(self.rig.home))])
                self.assertEqual([os.devnull] * 3, sorted(held)[:3])
                self.assertEqual(1, len([name for name in held if name.startswith('pipe:')]), held)

    @NEEDS_PROC
    def test_a_child_that_stalls_in_its_setup_keeps_no_lock(self):
        real_open, me = os.open, os.getpid()

        def stalled(path, *args, **more):
            if path == os.devnull and os.getpid() != me:
                time.sleep(self.HANG)
            return real_open(path, *args, **more)
        for place in ('at 3', 'above 3'):
            with self.subTest(place=place):
                self.setUp()
                self.add()
                spare = os.dup(3) if 3 in open_fds() else None  # what the test runner may have there
                if place == 'at 3' and spare is not None:
                    os.close(3)
                elif place == 'above 3' and spare is None:
                    os.dup2(0, 3)
                try:
                    with mock.patch.object(os, 'open', stalled), mock.patch.object(os, 'kill'):
                        with self.watcher.run_lock():
                            lock = os.stat(self.rig.home / 'donewatch.run.lock')
                            self.assertEqual(place == 'at 3', inode(os.fstat(3)) == inode(lock))
                            [pid] = self.check_no_evidence()
                        self.assertTrue(is_child(pid), 'it did not stall')

                        def again():
                            with self.watcher.run_lock():
                                pass
                        try:
                            accepted(self, again)
                        finally:
                            stuck = is_child(pid)
                    self.assertTrue(stuck)
                finally:
                    if spare is not None:
                        os.dup2(spare, 3)
                        os.close(spare)
                    elif place == 'above 3':
                        os.close(3)
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    @NEEDS_PROC
    def test_a_child_that_cannot_list_its_descriptors_does_not_look(self):
        self.add()
        self.watcher.call_timeout = 2
        real, me = os.listdir, os.getpid()

        def listdir(path='.'):
            if os.getpid() != me:
                raise FileNotFoundError(errno.ENOENT, 'no /proc')
            return real(path)
        with mock.patch.object(os, 'listdir', listdir):
            self.check_no_evidence()

    @NEEDS_PROC
    def test_the_child_cannot_be_made_to_run_a_program(self):
        self.add()
        self.watcher.call_timeout = 15
        trap, mark = self.rig.base / 'trap', self.rig.base / 'mark'
        trap.mkdir()
        for name in ('stat', 'sudo', 'python3', 'python', 'sh', 'env'):
            (trap / name).write_text('#!/bin/sh\necho %s >> %s\n' % (name, mark), encoding='utf-8')
            (trap / name).chmod(0o700)
        shadow = {'PATH': str(trap), 'PYTHONPATH': str(trap), 'PYTHONEXECUTABLE': str(trap / 'python3'), 'SHELL': 'sh'}

        def noted(name):
            def run(*args, **_):
                with open(mark, 'a', encoding='utf-8') as handle:
                    handle.write('%s %r\n' % (name, args))
                raise OSError(errno.EPERM, name)
            return run
        runs = {name: noted(name) for name in ('execv', 'execve', 'posix_spawn', 'posix_spawnp', 'system')
                if hasattr(os, name)}
        more = {'look': str(trap / 'stat'), 'python': str(trap / 'python3'), 'stat': str(trap / 'stat')}
        with mock.patch.dict(os.environ, shadow), mock.patch.object(sys, 'executable', str(trap / 'python3')), \
                mock.patch.object(sys, 'argv', [str(trap / 'python3'), '--look']), mock.patch.multiple(os, **runs), \
                mock.patch.object(subprocess, 'Popen', noted('Popen')), mock.patch.dict(self.watcher.config, more), \
                recorded_forks() as pids:
            self.run_pass()
        self.assertEqual('1', field(last_pass(self.rig.lines), 'fired'))
        self.assertFalse(mark.exists(), mark.exists() and mark.read_text(encoding='utf-8'))
        self.assertEqual(1, len(pids))

    def test_add_is_bounded_too(self):
        real = donewatch.open_own_root

        def hanging(root):
            time.sleep(self.HANG)
            return real(root)
        started = time.monotonic()
        with mock.patch.object(donewatch, 'open_own_root', hanging):
            with self.assertRaisesRegex(donewatch.Refused, 'could not be looked at'):
                self.watcher.add('lane1', self.folder, 'DONE-a')
        self.assertLess(time.monotonic() - started, self.HANG - 1)
        self.assertEqual([], self.watcher.watches())

    def test_add_refuses_when_the_close_of_the_root_fails(self):
        real, me = os.close, os.getpid()
        root = inode(os.lstat(self.root))

        def close(fd):
            mine = os.getpid() != me and inode(os.fstat(fd)) == root
            real(fd)
            if mine:
                raise OSError(errno.EIO, 'close')
        with mock.patch.object(os, 'close', close):
            with self.assertRaisesRegex(donewatch.Refused, 'could not be looked at'):
                self.watcher.add('lane1', self.folder, 'DONE-a')
        self.assertEqual([], self.watcher.watches())
        self.assertEqual(b'', self.rig.state_bytes())

    # The next ones call look() here, in this process, so that what it leaves open can be counted.

    def looked(self, folder=None):
        self.add(folder)
        watch = self.watcher.watches()[-1]
        before = len(open_fds())
        try:
            answer = self.watcher.look(watch)
        except OSError as error:
            answer = error
        self.assertEqual(before, len(open_fds()), 'descriptors left open')
        self.watcher.remove(watch['id'])
        return answer

    @NEEDS_PROC
    def test_a_look_leaves_no_descriptor_open(self):
        deep = self.rig.folder('lane1', 'b', 'c')
        self.rig.touch(os.path.join(deep, 'DONE-a'))
        os.symlink(deep, os.path.join(self.root, 'b', 'link'))
        self.assertEqual(4, len(self.looked(deep)[1]))
        self.assertEqual(('refused-not-directory', None), self.looked(os.path.join(self.root, 'b', 'link')))
        self.assertEqual(2, len(self.looked(os.path.join(self.root, 'b', 'later'))[1]))

    @NEEDS_PROC
    def test_a_root_that_is_not_ours_leaves_no_descriptor_open(self):
        self.add()
        [watch] = self.watcher.watches()
        before = len(open_fds())
        with of_another_user(self.root):
            self.assertEqual(('refused-root-not-own', None), self.watcher.look(watch))
        self.assertEqual(before, len(open_fds()))

    def failing_close(self, *numbers):
        """``os.close`` that closes, and then fails, for the calls with these numbers."""
        real, calls = os.close, []

        def close(fd):
            real(fd)
            calls.append(fd)
            if len(calls) in numbers:
                raise OSError(errno.EIO, 'close %d' % len(calls))
        return mock.patch.object(os, 'close', close)

    @NEEDS_PROC
    def test_a_close_that_fails_leaves_no_other_descriptor_open(self):
        deep = self.rig.folder('lane1', 'b', 'c')
        self.rig.touch(os.path.join(deep, 'DONE-a'))
        self.add(deep)
        [watch] = self.watcher.watches()
        for numbers in ((1,), (2,), (3,), (1, 2, 3)):
            with self.subTest(numbers=numbers):
                before = open_fds()
                with self.failing_close(*numbers):
                    try:
                        answer = self.watcher.look(watch)
                    except OSError as error:
                        answer = error
                left = sorted(open_fds() - before)
                for fd in left:
                    os.close(fd)
                self.assertEqual([], left)
                self.assertEqual((None, None), answer)  # it failed, so it is no evidence

    def test_every_descriptor_is_closed_and_the_first_error_is_kept(self):
        self.assertTrue(hasattr(donewatch, 'close_all'), 'close_all is absent')
        for numbers, first in (((), None), ((2, 3), 'close 2')):
            with self.subTest(numbers=numbers):
                fds = [os.open(self.root, os.O_RDONLY) for _ in range(3)]
                with self.failing_close(*numbers):
                    error = donewatch.close_all(fds)
                self.assertEqual(first, error and error.strerror)
                for fd in fds:
                    self.assertRaises(OSError, os.fstat, fd)

    def test_a_root_is_closed_after_any_exception(self):
        for error in (OSError(errno.EIO, 'stat'), KeyboardInterrupt(), MemoryError(), RuntimeError('any')):
            with self.subTest(error=type(error).__name__):
                before = open_fds()
                with mock.patch.object(os, 'fstat', side_effect=error):
                    try:
                        answer = donewatch.open_own_root(self.root)
                    except BaseException as raised:
                        answer = raised
                left = sorted(open_fds() - before)
                for fd in left:
                    os.close(fd)
                self.assertEqual([], left)
                self.assertEqual((None, 'refused-root-not-own') if isinstance(error, OSError) else error, answer)

    def test_a_refused_root_whose_close_fails_is_still_refused(self):
        with of_another_user(self.root), self.failing_close(1):
            try:
                answer = donewatch.open_own_root(self.root)
            except OSError as error:
                answer = error
        self.assertEqual((None, 'refused-root-not-own'), answer)

    @NEEDS_PROC
    def test_a_folder_on_another_mount_is_refused_and_not_looked_into(self):
        self.watcher.call_timeout = 15
        deep = self.rig.folder('lane1', 'b', 'c')
        self.rig.touch(os.path.join(deep, 'DONE-a'))
        for mounted in (os.path.join(self.root, 'b'), deep):
            with self.subTest(mounted=os.path.relpath(mounted, self.root)):
                del self.rig.lines[:]
                self.add(deep)
                with altered([mounted], st_dev=1), recorded_looks() as looks:
                    self.run_pass()
                self.assertEqual([], [l for l in self.rig.lines if ' FIRED ' in l])
                self.assertEqual(1, len([l for l in self.rig.lines
                                         if ' REFUSED refused-not-directory lane1 %s ' % deep in l]))
                self.assertNotIn(inode(os.lstat(os.path.join(deep, 'DONE-a'))), looks)
                self.assertEqual([], self.watcher.watches())

    @NEEDS_PROC
    def test_the_domains_are_checked_when_a_folder_is_missing_too(self):
        os.utime(self.root, (-5, -5))
        missing = os.path.join(self.root, 'later')
        self.assertEqual((None, None), self.looked(missing))
        self.add(missing)
        self.watcher.call_timeout = 15
        self.check_no_evidence()


@NEEDS_POSIX
class TrustTests(unittest.TestCase):
    """M4 and C-R754-08/10: the programs are fixed, the config folder is private, a name is shown safely."""

    def setUp(self):
        needs_program(self)

    def test_the_config_cannot_name_a_program(self):
        for key in ('stat', 'sudo'):
            with self.subTest(key=key):
                rig = Rig(self)
                rig.write_config({'users': {'lane1': [rig.roots['lane1']]}, key: '/usr/bin/env'})
                code, shown = rig.main('list')
                self.assertEqual(2, code, shown)
                self.assertIn('unknown field: ' + key, shown)

    @NEEDS_PROC
    def test_the_programs_are_the_fixed_two(self):
        rig = Rig(self, users=['lane1', 'lane2'])
        watcher = rig.watcher(own_user='lane2')
        for user in ('lane1', 'lane2'):
            watcher.add(user, rig.folder(user, 'a'), 'DONE-a')
        with mock.patch.dict(watcher.config, stat='/usr/bin/env', sudo='/usr/bin/env'):
            calls = watcher.plan_calls(watcher.watches())
        # The own user (lane2) has no call at all: its lookup starts no program.
        self.assertEqual([[SUDO, '-n', '-u', 'lane1', '--', STAT]], [call.argv[:6] for call in calls])

    def test_the_cli_never_sets_the_runner(self):
        self.assertIn('runner', inspect.signature(donewatch.Watcher.__init__).parameters)
        with mock.patch.object(donewatch, 'Watcher', side_effect=donewatch.Refused('stop')) as made, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, donewatch.main(['--config', '/x/donewatch.json', 'list']))
        self.assertEqual([mock.call('/x/donewatch.json')], made.call_args_list)
        self.assertIsInstance(Rig(self).watcher(runner=None).runner, donewatch.Runner)

    def test_the_example_config_loads(self):
        rig = Rig(self)
        shutil.copyfile(PROGRAM.parent / 'donewatch.json.example', rig.config_path)
        self.assertEqual({'users', 'limits'}, set(json.loads(rig.config_path.read_text(encoding='utf-8'))))
        self.assertEqual((0, ''), rig.main('list'))

    def test_an_unknown_field_name_is_shown_safely(self):
        rig = Rig(self, extra={'\x1b[31m\nforged line\u202e\ud800' + 'x' * 5000: 1})
        code, shown = rig.main('list')
        self.assertEqual(2, code)
        self.assertIn('unknown field', shown)
        self.assertEqual(1, len(shown.splitlines()))
        self.assertRegex(shown, r'\A[ -~]{1,200}\n\Z')

    def test_a_config_folder_others_can_write_is_refused(self):
        for mode in (0o770, 0o702, 0o1777):
            with self.subTest(mode=oct(mode)):
                rig = Rig(self)
                os.chmod(rig.home, mode)
                for command in (['list'], ['run', '--once']):
                    code, shown = rig.main(*command)
                    self.assertEqual(2, code, shown)
                    self.assertIn('config folder', shown)
                self.assertEqual(['donewatch.json'], os.listdir(rig.home))

    def other_instance(self, rig):
        """A second config folder, and a link in the first one that leads just below it."""
        other = rig.base / 'other'
        (other / 'deep').mkdir(parents=True)
        os.chmod(other, 0o700)
        shutil.copy2(rig.config_path, other / 'donewatch.json')
        os.symlink(other / 'deep', rig.home / 'link')
        return other

    def test_a_link_and_a_parent_step_cannot_pair_one_config_with_another_folders_state(self):
        rig = Rig(self)
        other = self.other_instance(rig)
        self.assertEqual(0, rig.main('add', '--user', 'lane1', '--dir', rig.folder('lane1', 'a'), '--done', 'DONE-a')[0])
        before = rig.state_bytes()
        rig.config_path = rig.home / 'link' / '..' / 'donewatch.json'  # the kernel opens other/donewatch.json
        self.assertTrue(os.path.samefile(rig.config_path, other / 'donewatch.json'))
        self.assertEqual((0, ''), rig.main('list'))
        self.assertEqual(0, rig.main('add', '--user', 'lane1', '--dir', rig.folder('lane1', 'b'), '--done', 'DONE-b')[0])
        self.assertEqual(0, rig.main('run', '--once')[0])
        self.assertEqual(before, rig.state_bytes())
        self.assertFalse((rig.home / 'donewatch.log').exists())
        self.assertEqual({'deep', 'donewatch.json', 'donewatch.state.json', 'donewatch.log', 'donewatch.lock',
                          'donewatch.run.lock'}, set(os.listdir(other)))

    def test_the_config_folder_is_resolved_once(self):
        rig = Rig(self)
        other = self.other_instance(rig)
        door = rig.base / 'door'
        os.symlink(rig.home, door)
        rig.config_path = door / 'donewatch.json'
        with mock.patch.object(os, 'open', side_effect=os.open) as opened:
            watcher = accepted(self, rig.watcher)
        self.assertEqual([str(rig.home / 'donewatch.json')], [str(call.args[0]) for call in opened.call_args_list])
        door.unlink()
        os.symlink(other, door)
        watcher.add('lane1', rig.folder('lane1', 'a'), 'DONE-a')
        watcher.run_pass()
        self.assertEqual({'deep', 'donewatch.json'}, set(os.listdir(other)))
        self.assertTrue((rig.home / 'donewatch.state.json').exists())

    def test_a_config_path_the_system_cannot_follow_is_refused(self):
        rig = Rig(self)
        for step in ('missing', 'missing/deeper', 'donewatch.json'):
            with self.subTest(step=step):
                back = '/'.join(['..'] * len(step.split('/')))
                rig.config_path = '%s/%s/%s/donewatch.json' % (rig.home, step, back)  # its text leads to the config
                code, shown = rig.main('list')
                self.assertEqual((2, 1), (code, len(shown.splitlines())), shown)
                self.assertIn('refused to start', shown)
                self.assertEqual(['donewatch.json'], os.listdir(rig.home))
        os.mkdir(rig.home / 'there')
        rig.config_path = '%s/there/../donewatch.json' % rig.home
        self.assertEqual((0, ''), rig.main('list'))
        os.symlink('loop', rig.home / 'loop')
        rig.config_path = rig.home / 'loop' / 'donewatch.json'
        self.assertEqual(2, rig.main('list')[0])

    def test_the_checked_folder_must_be_a_real_folder(self):
        rig = Rig(self)
        os.symlink(rig.home, rig.base / 'door')
        for path in (rig.base / 'door', rig.config_path):
            with self.subTest(path=path.name):
                with self.assertRaisesRegex(donewatch.Refused, 'not a folder'):
                    donewatch.check_home(str(path))
        donewatch.check_home(str(rig.home))

    def test_a_config_folder_of_another_user_is_refused(self):
        rig = Rig(self)
        with mock.patch.object(os, 'getuid', return_value=os.getuid() + 1):
            code, shown = rig.main('list')
        self.assertEqual(2, code)
        self.assertIn('config folder belongs to another user', shown)


@NEEDS_POSIX
class StateTests(unittest.TestCase):
    """M7, RC 5-7, C-R754-06: a damaged state refuses in one line and is left byte-identical."""

    def setUp(self):
        needs_program(self)
        self.rig = Rig(self)
        self.folder = self.rig.folder('lane1', 'a')
        self.add = ['add', '--user', 'lane1', '--dir', self.folder, '--done', 'DONE-a']

    def watch(self, **more):
        return dict({'id': 'w-0123456789ab', 'user': 'lane1', 'dir': self.folder, 'done': 'DONE-a', 'blocked': [],
                     'registered_at': int(time.time()), 'ttl': 24 * HOUR}, **more)

    def state(self, *watches, **more):
        return json.dumps(dict({'schema': 1, 'watches': list(watches)}, **more))

    def check_refused(self, text, words):
        before = self.rig.damage_state(text)
        for command in (['list'], self.add, ['remove', 'w-0123456789ab'], ['run', '--once']):
            code, shown = self.rig.main(*command)
            self.assertEqual(2, code, (command[0], shown[:300]))
            self.assertEqual(1, len(shown.splitlines()), shown[:300])
            self.assertIn(words, shown)
            self.assertEqual(before, self.rig.state_bytes())
        self.assertEqual([], self.rig.sudo_calls())

    def test_the_undamaged_state_loads(self):
        self.rig.damage_state(self.state(self.watch()))
        code, shown = self.rig.main('list')
        self.assertEqual((0, 1), (code, len(shown.splitlines())), shown)

    def test_a_duplicated_watches_member_is_refused_and_never_overwritten(self):
        whole = self.state(self.watch())
        self.check_refused(whole[:-1] + ', "watches": []}', 'twice')

    def test_a_duplicated_member_inside_a_watch_is_refused(self):
        self.check_refused(self.state(self.watch()).replace('"ttl"', '"ttl": 3600, "ttl"'), 'twice')

    def test_a_duplicated_config_member_is_refused(self):
        text = self.rig.config_path.read_text(encoding='utf-8')
        self.rig.config_path.write_text(text[:-1] + ', "users": {"lane2": ["/x"]}}', encoding='utf-8')
        code, shown = self.rig.main('list')
        self.assertEqual(2, code, shown)
        self.assertIn('twice', shown)

    def test_a_missing_or_unsupported_schema_is_refused(self):
        self.check_refused(json.dumps({'watches': []}), 'schema')
        for schema in (0, 2, '1', None, True, 1.0, [1]):
            with self.subTest(schema=schema):
                self.check_refused(self.state(schema=schema), 'schema')

    def test_an_unknown_state_member_is_refused(self):
        self.check_refused(self.state(later=[]), 'not a donewatch state')

    def test_a_stored_user_that_is_not_a_name_is_refused(self):
        for user in (['lane1'], {'lane1': 1}, None, 7):
            with self.subTest(user=user):
                self.check_refused(self.state(self.watch(user=user)), 'w-0123456789ab')

    def test_a_registration_time_outside_the_sane_range_is_refused(self):
        now = int(time.time())
        for value in ('NaN', 'Infinity', '-Infinity', '1e999', '1' + '0' * 400, '1e300', '0', '-5', '1577836799',
                      str(now + 2 * 24 * HOUR), 'true', '"1800000000"', 'null'):
            with self.subTest(value=value[:12]):
                self.check_refused(self.state(self.watch(registered_at=777777777777)).replace('777777777777', value), 'refused to start')

    def test_a_registration_time_a_little_ahead_or_from_2020_loads(self):
        for value in (1577836800, time.time() + 23 * HOUR):
            with self.subTest(value=value):
                self.rig.damage_state(self.state(self.watch(registered_at=value)))
                self.assertEqual(0, self.rig.main('list')[0])

    def test_a_path_that_cannot_be_encoded_is_refused(self):
        self.check_refused(self.state(self.watch(dir=self.rig.roots['lane1'] + '/\ud800')), 'plain path')
        self.rig.damage_state(self.state())
        code, shown = self.rig.main('add', '--user=lane1', '--dir=%s/\udcff' % self.rig.roots['lane1'], '--done=DONE-a')
        self.assertEqual(3, code)
        self.assertIn('plain path', shown)

    def test_deeply_nested_json_is_refused(self):
        self.check_refused('[' * 200_000, 'nested')
        self.rig.damage_state(self.state())
        self.rig.config_path.write_text('{"users":' * 100_000, encoding='utf-8')
        code, shown = self.rig.main('list')
        self.assertEqual(2, code)
        self.assertEqual(1, len(shown.splitlines()))

    def test_an_interval_too_long_to_sleep_is_refused(self):
        for value in ('86401', '9' * 30):
            with self.subTest(value=value):
                code, shown = self.rig.main('run', '--once', '--interval', value)
                self.assertEqual(2, code, shown)
                self.assertIn('86400', shown)
        self.assertEqual(0, self.rig.main('run', '--once', '--interval', '86400')[0])

    def test_list_and_remove_work_on_a_state_over_a_lowered_cap(self):
        ids = []
        for name in ('a', 'b', 'c'):
            code, shown = self.rig.main('add', '--user', 'lane1', '--dir', self.rig.folder('lane1', name),
                                        '--done', 'DONE-' + name)
            self.assertEqual(0, code, shown)
            ids.append(shown.split()[-1])
        self.rig.write_config({'users': {'lane1': [self.rig.roots['lane1']]}, 'limits': {'watches': 1}})
        code, shown = self.rig.main('list')
        self.assertEqual((0, 3), (code, len(shown.splitlines())), shown)
        before = self.rig.state_bytes()
        for command in (self.add, ['run', '--once']):
            code, shown = self.rig.main(*command)
            self.assertEqual(2, code, shown)
            self.assertIn('cap', shown)
        self.assertEqual(before, self.rig.state_bytes())
        for wid in ids[:2]:
            code, shown = self.rig.main('remove', wid)
            self.assertEqual(0, code, shown)
        self.assertEqual(0, self.rig.main('run', '--once')[0])

    def test_a_state_damaged_during_the_pass_is_kept_and_the_pass_line_still_comes(self):
        path = self.rig.home / 'donewatch.state.json'
        self.assertEqual(0, self.rig.main(*self.add)[0])
        self.rig.touch(os.path.join(self.folder, 'DONE-a'))
        self.rig.sudo.write_text('#!/bin/sh\nprintf "{damaged" > %s\nshift 4\nexec "$@"\n' % path, encoding='utf-8')
        code, shown = self.rig.main('run', '--once')
        self.assertIn('ABORTED state:', shown)
        self.assertEqual('1', field(last_pass(shown.splitlines()), 'fired'))
        self.assertEqual(b'{damaged', self.rig.state_bytes())
        self.assertEqual(4, code)

    def test_run_once_is_not_a_success_after_an_aborted_pass(self):
        self.rig.damage_state('{damaged')
        with mock.patch.object(donewatch.Watcher, 'watches'):  # damaged after the check at the start
            code, shown = self.rig.main('run', '--once')
        self.assertIn('ABORTED state:', shown)
        self.assertEqual(4, code)


@NEEDS_POSIX
class LogTests(unittest.TestCase):
    """RC 4 with C-R754-07: a log is checked before it is promoted; a .1 that is not ours is left alone."""

    def setUp(self):
        needs_program(self)
        self.rig = Rig(self)
        self.watcher = self.rig.watcher()
        self.log, self.old = self.rig.home / 'donewatch.log', self.rig.home / 'donewatch.log.1'

    def seed(self, path, size, mode=0o600):
        path.write_bytes(b'x' * (size - 1) + b'\n')
        os.chmod(path, mode)

    def check_unwritable(self):
        self.watcher.run_pass()
        self.assertEqual(1, len([l for l in self.rig.lines if ' donewatch pass watches=' in l]))
        self.assertEqual(1, len([l for l in self.rig.lines if ' LOG-UNWRITABLE ' in l]), self.rig.lines)

    def test_a_group_readable_log_is_not_rotated(self):
        self.seed(self.log, donewatch.LOG_MAX_BYTES, 0o640)
        self.check_unwritable()
        self.assertFalse(self.old.exists())
        self.assertEqual((donewatch.LOG_MAX_BYTES, 0o640),
                         (self.log.stat().st_size, stat.S_IMODE(self.log.stat().st_mode)))

    def test_a_log_whose_mode_is_not_exactly_600_is_left_alone(self):
        for mode in (0o700, 0o1600):
            with self.subTest(mode=oct(mode)):
                self.setUp()
                self.seed(self.log, 9, mode)
                self.check_unwritable()
                self.assertIn('chmod 600', [l for l in self.rig.lines if ' LOG-UNWRITABLE ' in l][0])
                self.assertEqual((9, mode), (self.log.stat().st_size, stat.S_IMODE(self.log.stat().st_mode)))

    def test_an_old_log_of_exactly_the_bound_is_replaced(self):
        self.seed(self.log, donewatch.LOG_MAX_BYTES)
        self.seed(self.old, donewatch.LOG_MAX_BYTES)
        self.watcher.run_pass()
        self.assertEqual([], [l for l in self.rig.lines if ' LOG-UNWRITABLE ' in l])
        self.assertEqual(1, len(self.rig.log_lines()))

    def test_an_oversized_log_is_not_promoted(self):
        self.seed(self.log, donewatch.LOG_MAX_BYTES + 1)
        self.check_unwritable()
        self.assertFalse(self.old.exists())
        self.assertEqual(donewatch.LOG_MAX_BYTES + 1, self.log.stat().st_size)

    def test_an_old_log_that_is_not_ours_is_left_alone(self):
        for name, make in (('group-readable', lambda: self.seed(self.old, 9, 0o640)),
                           ('owner-executable', lambda: self.seed(self.old, 9, 0o700)),
                           ('read-only', lambda: self.seed(self.old, 9, 0o400)),
                           ('oversized', lambda: self.seed(self.old, donewatch.LOG_MAX_BYTES + 1)),
                           ('link', lambda: os.symlink(self.rig.config_path, self.old)),
                           ('folder', lambda: self.old.mkdir())):
            with self.subTest(name=name):
                self.setUp()
                self.seed(self.log, donewatch.LOG_MAX_BYTES)
                make()
                before = os.lstat(self.old)
                self.check_unwritable()
                self.assertEqual(before.st_ino, os.lstat(self.old).st_ino)
                self.assertEqual(donewatch.LOG_MAX_BYTES, self.log.stat().st_size)

    def test_a_line_written_only_in_part_is_reported(self):
        with mock.patch.object(os, 'write', return_value=1):
            self.check_unwritable()


if __name__ == '__main__':
    unittest.main()
