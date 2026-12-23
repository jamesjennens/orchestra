"""The DONE watch (kittrial-5bb.754): tools/donewatch/donewatch.py.

It watches lane DONE and BLOCKED markers in other users' folders with ONE privileged call per lane user per
pass (``sudo -n -u USER -- stat --printf ... -- paths``), prunes what fired, went stale or was refused, refuses to
grow past its caps with a sentence, writes one line per pass to a bounded log, never builds a shell, never follows
a symbolic link and never opens a marker.

Every test runs on temporary trees with a FAKE counting sudo (a script that records each call and runs the rest of
its arguments as the calling user) and the real ``stat``. No real sudo and no lane folder is ever touched.
"""
import ast
import builtins
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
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
STAT = shutil.which('stat') or '/usr/bin/stat'
HOUR = 3600
T0 = 1_800_000_000.0


def needs_program(test):
    test.assertIsNotNone(donewatch, 'tools/donewatch/donewatch.py is absent')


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
        document = {'sudo': str(self.sudo), 'stat': STAT, 'users': {u: [r] for u, r in self.roots.items()}}
        if limits:
            document['limits'] = limits
        if extra:
            document.update(extra)
        self.write_config(document)
        self.now = [T0]
        self.lines = []

    def write_config(self, document):
        self.config_path.write_text(json.dumps(document), encoding='utf-8')
        os.chmod(self.config_path, 0o600)

    def watcher(self, **more):
        return donewatch.Watcher(str(self.config_path), clock=lambda: self.now[0], out=self.lines.append,
                                 own_user='nobody-here', **more)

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
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = donewatch.main(['--config', str(self.config_path)] + list(args))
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

    def test_the_call_is_an_argument_list_with_sudo_n_u_and_stat_without_follow(self):
        rig = Rig(self)
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a', 'out')
        watcher.add('lane1', folder, 'DONE-a', ['BLOCKED-a.md'])
        [call] = watcher.plan_calls(watcher.watches())
        self.assertEqual([str(rig.sudo), '-n', '-u', 'lane1', '--', STAT], call.argv[:6])
        self.assertTrue(call.argv[6].startswith('--printf='))
        self.assertEqual('--', call.argv[7])
        self.assertNotIn('-L', call.argv)
        self.assertNotIn('--dereference', call.argv)
        self.assertEqual(rig.roots['lane1'], call.argv[8])
        self.assertIn(os.path.join(folder, 'DONE-a'), call.argv)
        self.assertTrue(call.privileged)

    def test_the_programs_own_user_is_statted_without_sudo(self):
        rig = Rig(self)
        watcher = donewatch.Watcher(str(rig.config_path), clock=lambda: rig.now[0], out=rig.lines.append,
                                    own_user='lane1')
        folder = rig.folder('lane1', 'a', 'out')
        watcher.add('lane1', folder, 'DONE-a')
        rig.touch(os.path.join(folder, 'DONE-a'))
        watcher.run_pass()
        self.assertEqual([], rig.sudo_calls())
        line = last_pass(rig.lines)
        self.assertEqual(('1', '0', '1'), (field(line, 'calls'), field(line, 'sudo'), field(line, 'fired')))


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
        self.rig.now[0] = T0 - 30 * 24 * HOUR
        self.watcher.run_pass()
        self.assertEqual(1, len(self.watcher.watches()))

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

    def test_t6_no_shell_is_ever_built(self):
        source = PROGRAM.read_text(encoding='utf-8')
        tree = ast.parse(source)
        for needle in ('shell=True', 'os.system', 'os.popen', 'sh -c', "'-c'", 'os.exec', 'os.spawn'):
            self.assertNotIn(needle, source)
        runs = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and \
                    isinstance(node.func.value, ast.Name) and node.func.value.id == 'subprocess':
                self.assertEqual('run', node.func.attr)
                runs += 1
                for keyword in node.keywords:
                    self.assertNotEqual('shell', keyword.arg)
                self.assertFalse(isinstance(node.args[0], (ast.Constant, ast.JoinedStr, ast.BinOp)))
        self.assertEqual(1, runs)

    def test_t6_the_subprocess_gets_a_list_and_a_minimal_environment(self):
        rig = Rig(self)
        watcher = rig.watcher()
        watcher.add('lane1', rig.folder('lane1', 'a'), 'DONE-a')
        seen = []
        real = subprocess.run

        def spy(argv, **kwargs):
            seen.append((argv, kwargs))
            return real(argv, **kwargs)
        with mock.patch.object(donewatch.subprocess, 'run', side_effect=spy):
            watcher.run_pass()
        [(argv, kwargs)] = seen
        self.assertIsInstance(argv, list)
        self.assertFalse(kwargs.get('shell'))
        self.assertEqual({'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}, kwargs.get('env'))
        self.assertTrue(kwargs.get('timeout'))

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
        watcher = rig.watcher()
        folder = rig.folder('lane1', 'a')
        watcher.add('lane1', folder, 'DONE-a', ['BLOCKED-a'])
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
            watcher.run_pass()
        self.assertEqual(1, len([l for l in rig.lines if ' FIRED ' in l]))
        own = {str(rig.home / name) for name in ('donewatch.json', 'donewatch.state.json', 'donewatch.log',
                                                 'donewatch.log.1', 'donewatch.lock')}
        for path in opened:
            self.assertTrue(path in own or path.startswith(str(rig.home / 'donewatch.state.json.tmp-'))
                            or path == os.devnull, path)
        self.assertFalse([p for p in opened if p.startswith(rig.roots['lane1'])])


class PlatformTests(unittest.TestCase):
    def setUp(self):
        needs_program(self)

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
        code = ('import sys; sys.modules["fcntl"] = None; sys.modules["pwd"] = None; '
                'sys.path.insert(0, %r); import donewatch; print("imported")' % str(PROGRAM.parent))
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

    def test_a_second_run_is_refused_while_one_holds_the_run_lock(self):
        rig = Rig(self)
        first = rig.watcher()
        with first.run_lock():
            code, shown = rig.main('run', '--once')
        self.assertEqual(2, code)
        self.assertIn('already running', shown)
        self.assertEqual(0, rig.main('run', '--once')[0])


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


if __name__ == '__main__':
    unittest.main()
