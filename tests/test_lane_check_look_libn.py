"""How the lane check looks: its one command, its answers, and the process tree (kittrial-libn S2).

No test reaches a real tmux server, runs a real sudo or needs another account: every tmux path is the
wrapper of ``lane_private_tmux_libn``, sudo is a script that records its words, and other users' processes
are a small made-up /proc whose owners are handed in as a function.
"""
import ast
import hashlib
import inspect
import os
import py_compile
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane_private_tmux_libn as private  # noqa: E402

lane_io, NO_IO = private.load('lane_io')
lane_check, NO_CHECK = private.load('lane_check')

KIT = private.KIT
POSIX_ONLY = {'fcntl', 'pwd', 'grp', 'pty', 'tty', 'termios', 'resource', 'syslog', 'crypt', 'posix'}
ME, LANE, OTHER = 1000, 1501, 1777             # the checker, the lane user, somebody else, in made-up trees
WHOLE = 'test_no_tmux_call_of_the_module_goes_out_without_a_private_server'

setUpModule = private.guard_on
tearDownModule = private.guard_off


class Look(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(lane_io, NO_IO)
        self.assertTrue(hasattr(lane_io, 'call'), 'lane_io has no call')
        self.assertIsNotNone(lane_check, NO_CHECK)

    def scratch(self):
        folder = os.path.realpath(tempfile.mkdtemp(prefix='libn-'))
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    def script(self, folder, name, body):
        path = os.path.join(folder, name)
        with open(path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write('#!/bin/sh\n' + body)
        os.chmod(path, 0o700)
        return path

    def fake_sudo(self, folder):
        """Records its words and its environment, and runs the rest as this account."""
        return self.script(folder, 'fake-sudo', "printf '%%s\\n' \"$*\" >> '%s/sudo-calls'\nenv > '%s/sudo-env'\n"
                                                'shift 4\nexec "$@"\n' % (folder, folder))

    def sudo_calls(self, folder):
        path = Path(folder, 'sudo-calls')
        return path.read_text(encoding='utf-8').splitlines() if path.exists() else []

    def made_up(self, processes=(), uptime=1000.0, first=True):
        """(Processes, folder) over a made-up /proc. Each process: pid, owner, and what differs from the usual."""
        folder = self.scratch()
        Path(folder, 'uptime').write_text('%.2f 1.00\n' % uptime, encoding='ascii')
        owners = {}
        rows = [dict(pid=1, owner=0, comm='systemd', words=['/sbin/init'], parent=0)] if first else []
        for row in rows + list(processes):
            here = Path(folder, str(row['pid']))
            here.mkdir()
            owners[str(here)] = row['owner']
            started = int((uptime - row.get('age', 500)) * 100)
            real = row.get('real', row['owner'])
            here.joinpath('stat').write_text('%d (%s) %s %d %s %d 0 0\n' % (
                row['pid'], row.get('comm', 'x'), row.get('state', 'S'), row.get('parent', 1), ' '.join(['0'] * 17), started),
                encoding='ascii')
            here.joinpath('cmdline').write_bytes(b''.join(os.fsencode(word) + b'\0' for word in row.get('words', ['/bin/x'])))
            here.joinpath('status').write_text('Name:\t%s\nUmask:\t0022\nUid:\t%d\t%d\t%d\t%d\nGid:\t7\t7\t7\t7\n' % (
                row.get('comm', 'x'), real, row['owner'], row['owner'], row['owner']), encoding='ascii')
        return lane_check.Processes(folder, owner_of=lambda path, info: owners.get(path, info.st_uid), ticks=100), folder

    def session(self, *panes, name=b'orc-lane1'):
        session = lane_check.Session(name, 5)
        session.panes.extend(panes)
        return session


class WordsTests(Look):
    def test_the_words_of_the_call_are_exactly_these(self):
        tail = ['/usr/bin/timeout', '-s', 'KILL', '8', '/usr/bin/tmux', '-N', 'list-panes', '-a', '-F',
                '#{session_created} #{pane_pid} #{pane_dead} #{session_name}']
        self.assertEqual(['/usr/bin/sudo', '-n', '-u', 'lane1', '--'] + tail, lane_check.look_words('lane1'))
        self.assertEqual(tail, lane_check.look_words('owner', own=True))

    def test_the_limits_are_these(self):
        self.assertEqual((10.0, 65536, 4096), (lane_io.DEADLINE, lane_io.OUT_LIMIT, lane_io.ERR_LIMIT))
        self.assertEqual((50.0, 10.0), (lane_check.LAST_START, lane_check.LEFT_OVER))
        self.assertEqual({'LC_ALL': 'C', 'PATH': '/usr/bin:/bin'}, lane_io.ENVIRONMENT)
        self.assertEqual('/proc', inspect.signature(lane_check.Processes.__init__).parameters['proc'].default)
        for name, path in (('sudo', '/usr/bin/sudo'), ('timeout', '/usr/bin/timeout'), ('tmux', '/usr/bin/tmux')):
            self.assertEqual(path, inspect.signature(lane_check.look).parameters[name].default)


class AnswerTests(Look):
    """Every answer of the plan's table, from an ``Answer`` made here."""

    def read(self, code=0, out=b'', err=b'', reason=None):
        return lane_check.read_answer(lane_io.Answer(reason, code, out, err))

    def test_sessions_and_their_panes(self):
        found = self.read(out=b'1700000000 41 0 orc-lane1\n1700000000 42 1 orc-lane1\n1700000009 43 0 two words\n')
        self.assertIsNone(found.reason)
        self.assertEqual([(b'orc-lane1', 'orc-lane1', 1700000000, [(41, False), (42, True)]),
                          (b'two words', 'two words', 1700000009, [(43, False)])],
                         [(one.name, one.shown, one.created, one.panes) for one in found.sessions])

    def test_no_server_is_a_fact_in_both_forms(self):
        for said in (b'no server running on /tmp/tmux-1501/default\n',
                     b'error connecting to /tmp/tmux-1501/default (No such file or directory)\n'):
            found = self.read(1, err=said)
            self.assertEqual((None, []), (found.reason, found.sessions), said)

    def test_a_refused_sudo_is_cannot_check_never_missing(self):
        for code, out, err in ((1, b'', b'sudo: a password is required\n'), (1, b'', b''), (0x7f, b'', b'x'), (127, b'', b''),
                               (1, b'', b'error connecting to /tmp/tmux-1501/default (Permission denied)\n'),
                               (1, b'x\n', b'no server running on /tmp/x\n'), (2, b'', b'no server running on /tmp/x\n'),
                               (1, b'', b'sudo: warning\nno server running on /tmp/x\n'),
                               (1, b'', b'no server running on /tmp/x\nand more\n'),
                               (-15, b'', b''), (3, b'1 2 0 orc-lane1\n', b'')):
            with self.subTest(code=code, err=err):
                found = self.read(code, out, err)
                self.assertEqual(('route-failed', None), (found.reason, found.sessions))

    def test_a_call_that_was_killed_is_call_timeout(self):
        for code in (137, -9):                # what sudo passes on, and what a direct parent sees
            self.assertEqual('call-timeout', self.read(code, b'1 2 0 orc-lane1\n').reason)
        for reason in ('call-timeout', 'bad-output', 'route-failed'):
            found = self.read(reason=reason)
            self.assertEqual((reason, None), (found.reason, found.sessions))

    def test_every_code_of_a_timeout_past_its_limit_is_call_timeout(self):
        """MUST 3 of r2: 124 is what ``timeout`` documents for it, and no code of tmux, which ends with 0 or 1."""
        for code in (137, -9, 124):
            for out, err in ((b'', b''), (b'1 2 0 orc-lane1\n', b'')):
                with self.subTest(code=code, out=out):
                    found = self.read(code, out, err)
                    self.assertEqual(('call-timeout', None), (found.reason, found.sessions))
        for code in (3, 1, 2, 123, 125, 126, 127):             # 125 to 127: ``timeout`` could not run the command
            with self.subTest(code=code):
                self.assertEqual('route-failed', self.read(code).reason)

    def test_one_line_that_does_not_parse_spoils_the_answer(self):
        good = b'1 2 0 orc-lane1\n'
        for bad in (b'\n', b'hello\n', b'1 2 orc-lane1\n', b'1 2 2 orc-lane1\n', b'1 -2 0 orc-lane1\n', b'1 2 0 \n',
                    b'1  2 0 orc-lane1\n', b'1 2 0 orc-cut', b'x 2 0 orc-lane1\n'):
            with self.subTest(bad=bad):
                found = self.read(out=good + bad)
                self.assertEqual(('bad-output', None), (found.reason, found.sessions))
        self.assertEqual([], self.read().sessions)             # a server that has no session


class NameTests(Look):
    def cleaned(self, name):
        """A cleaning that breaks is a FAIL."""
        try:
            return lane_check.clean(name)
        except Exception as error:
            return error

    def marked(self, text, name):
        return text + '~' + hashlib.sha256(name).hexdigest()[:8]

    def test_a_control_character_in_a_session_name_is_not_printed_or_sent(self):
        name = b'orc-\x1b[31mred\x07"\\\xc2\x9b'
        found = lane_check.read_answer(lane_io.Answer(None, 0, b'1 2 0 ' + name + b'\n', b''))
        shown = found.sessions[0].shown
        self.assertRegex(shown, r'\A[ -~]{1,64}\Z')
        self.assertNotIn('"', shown)
        self.assertNotIn('\\', shown)
        self.assertEqual(self.marked('orc-?[31mred?????', name), shown)
        self.assertEqual(name, found.sessions[0].name)         # what is compared stays the real one

    def test_two_names_that_look_the_same_when_cleaned_stay_two(self):
        for one, two in ((b'orc-\x01', b'orc-\x02'), (b'x' * 70, b'x' * 71), (b'orc-?', b'orc-\x01')):
            self.assertNotEqual(self.cleaned(one), self.cleaned(two))

    def test_an_ordinary_name_is_unchanged_and_none_is_longer_than_64(self):
        for name in (b'orc-lane1', b'two words', b'x' * 64, b'~'):
            self.assertEqual(name.decode('ascii'), self.cleaned(name))
        for name in (b'x' * 65, b'x' * 5000, b'\xff' * 64, b'\x00' * 56):
            self.assertEqual(64, len(self.cleaned(name)), name[:3])
        self.assertEqual(self.marked('x' * 55, b'x' * 65), self.cleaned(b'x' * 65))

    def test_a_name_that_is_not_utf8_is_cleaned(self):
        for name, text in ((b'orc-\xff\xfe', 'orc-??'), (b'orc-\xc3\xa9', 'orc-??'), (b'\xe2\x82', '??')):
            self.assertEqual(self.marked(text, name), self.cleaned(name))
        found = lane_check.read_answer(lane_io.Answer(None, 0, b'1 2 0 a\xc2\x85b\n1 3 0 \xff\n', b''))
        self.assertEqual([b'a\xc2\x85b', b'\xff'], [session.name for session in found.sessions])


@unittest.skipUnless(private.LINUX, 'needs POSIX pipes and Linux commands')
class CallTests(Look):
    """``lane_io.call`` with programs that misbehave."""

    def test_an_ordinary_command(self):
        answer = lane_io.call(['/bin/sh', '-c', 'echo out; echo err >&2; pwd; exit 3'])
        self.assertEqual((None, 3, b'out\n/\n', b'err\n'), (answer.reason, answer.code, answer.out, answer.err))
        self.assertEqual('route-failed', lane_io.call(['/nonexistent/program']).reason)

    def test_huge_output_is_cut_off_and_is_bad_output(self):
        """1 MiB of lines that would parse, so that only the cap can refuse them."""
        line = '1 2 0 orc-' + 'x' * 53
        flood = [sys.executable, '-c', 'import sys\nsys.stdout.write(%r * 16384)' % (line + '\n')]
        answer = lane_io.call(flood)
        self.assertEqual(('bad-output', b'', None), (answer.reason, answer.out, answer.code))
        self.assertEqual('bad-output', lane_check.read_answer(answer).reason)
        full = lane_io.call([sys.executable, '-c', 'import sys\nsys.stdout.write("x" * 65536)'])
        self.assertEqual((None, 65536), (full.reason, len(full.out)))
        self.assertEqual('bad-output', lane_io.call([sys.executable, '-c', 'import sys\nsys.stdout.write("x" * 65537)']).reason)

    def test_a_flood_of_errors_is_cut_off_and_is_bad_output(self):
        def errors(count):
            return lane_io.call([sys.executable, '-c', 'import sys\nsys.stderr.write("x" * %d)\nprint("1 2 0 orc-lane1")' % count])
        answer = errors(1 << 20)
        self.assertEqual(('bad-output', b''), (answer.reason, answer.err))
        self.assertEqual('bad-output', errors(4097).reason)
        self.assertEqual((None, 4096), (errors(4096).reason, len(errors(4096).err)))

    def test_a_sudo_that_hangs_ends_at_the_parents_deadline(self):
        for how in ('sleeps', 'closes'):
            with self.subTest(how=how):
                answer = private.in_child('test_lane_check_look_libn', 'hang', 8, how)
                self.assertIsInstance(answer, list, answer)
                self.assertEqual('call-timeout', answer[0])
                self.assertLess(answer[1], 5)

    def test_a_sudo_that_may_not_be_killed_does_not_hold_the_check(self):
        """The kill raises EPERM, as for a process of root, so nothing is killed and nobody may be waited for."""
        answer = private.in_child('test_lane_check_look_libn', 'hang', 8, 'refuses')
        self.assertIsInstance(answer, list, answer)
        self.assertEqual('call-timeout', answer[0])
        self.assertLess(answer[1], 5)
        self.assertEqual([True, 1], answer[2:])                # it was asked to kill its own child, once

    def test_a_child_that_can_be_killed_is_killed(self):
        folder = self.scratch()
        begun = time.monotonic()
        answer = lane_io.call(['/bin/sh', '-c', 'echo $$ > %s/pid; exec sleep 60' % folder], deadline=0.7)
        self.assertEqual('call-timeout', answer.reason)
        self.assertLess(time.monotonic() - begun, 10)
        pid = int(Path(folder, 'pid').read_text(encoding='ascii'))
        for _ in range(200):
            lane_io.call(['/bin/true'])                        # the next call looks at it again, and it is gone
            if not os.path.exists('/proc/%d' % pid):
                break
            time.sleep(0.02)
        self.assertFalse(os.path.exists('/proc/%d' % pid))

    def test_the_inner_timeout_is_told_apart(self):
        """The real ``timeout``: past its limit it ends by the signal, and a healthy command keeps its code."""
        killed = lane_io.call(['/usr/bin/timeout', '-s', 'KILL', '0.2', '/bin/sleep', '30'])
        self.assertEqual('call-timeout', lane_check.read_answer(killed).reason,
                         'timeout -s KILL ended with code %r, reason %r' % (killed.code, killed.reason))
        self.assertEqual(3, lane_io.call(['/usr/bin/timeout', '-s', 'KILL', '8', '/bin/sh', '-c', 'exit 3']).code)

    def test_a_start_that_never_ends_is_ended_by_the_parents_deadline(self):
        """C-LIBN-S12-02: the deadline covers starting the child. In a child with a limit."""
        answer = private.in_child('test_lane_check_look_libn', 'blocked_start', 8, 'never')
        self.assertIsInstance(answer, list, answer)
        self.assertEqual('call-timeout', answer[0])
        self.assertLess(answer[1], 3)
        self.assertEqual(1, answer[2])                         # it is kept, and looked at again

    def test_a_child_that_starts_too_late_is_ended_and_not_forgotten(self):
        answer = private.in_child('test_lane_check_look_libn', 'blocked_start', 20, 'late')
        self.assertIsInstance(answer, list, answer)
        self.assertEqual('call-timeout', answer[0])
        self.assertEqual([1, -signal.SIGKILL, True, 0], answer[2:])     # kept, killed, its pipes closed, then dropped

    def test_the_start_does_not_stop_the_threads_of_the_check(self):
        """With vfork the interpreter stands still, and with it the deadline, until the new program runs. A
        ``user`` makes Python take fork; it is the account the child has anyway."""
        given, real = [], subprocess.Popen

        def popen(*arguments, **options):
            given.append(options)
            return real(*arguments, **options)

        with mock.patch.object(lane_io.subprocess, 'Popen', popen):
            answer = lane_io.call(['/usr/bin/id', '-u'])
        self.assertEqual([os.getuid()], [options.get('user') for options in given])
        self.assertEqual((0, b'%d\n' % os.getuid()), (answer.code, answer.out))

    def test_an_error_of_the_start_that_is_no_oserror_is_not_swallowed(self):
        with self.assertRaises(ValueError):
            lane_io.call(['/bin/true', 'nul\0'])
        self.assertEqual('route-failed', lane_io.call(['/nonexistent/program']).reason)

    def test_no_pipe_is_left_open(self):
        before = len(os.listdir('/proc/self/fd'))
        for words in (['/bin/true'], ['/bin/sleep', '30'], ['/nonexistent/program']):
            for _ in range(3):
                lane_io.call(words, deadline=0.1 if words[0] == '/bin/sleep' else 10)
        self.assertEqual(before, len(os.listdir('/proc/self/fd')))


def hang(how):
    """Run in a child by the hang tests: [reason, seconds, was only its own child killed, how many kills]."""
    asked, started, real = [], [], subprocess.Popen

    def popen(*arguments, **options):
        started.append(real(*arguments, **options))
        return started[-1]

    def refuse(pid, number):
        asked.append(pid)
        raise PermissionError(1, 'not permitted')

    words = ['/bin/sh', '-c', 'exec >&- 2>&-; exec sleep 25'] if how == 'closes' else ['/bin/sleep', '25']
    options = {'kill': refuse} if how == 'refuses' else {}
    begun = time.monotonic()
    with mock.patch.object(lane_io.subprocess, 'Popen', popen):
        answer = lane_io.call(words, deadline=0.5, **options)
    taken = time.monotonic() - begun
    for child in started:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGKILL)
    return [answer.reason, taken, asked == [child.pid for child in started], len(asked)]


def blocked_start(how):
    """Run in a child: [reason, seconds, how many are kept], and for ``late`` how the child ended, whether its
    pipes are closed and how many are kept after the next call."""
    gate, started, real = threading.Event(), [], subprocess.Popen

    def popen(*arguments, **options):
        gate.wait()
        started.append(real(*arguments, **options))
        return started[-1]

    begun = time.monotonic()
    with mock.patch.object(lane_io.subprocess, 'Popen', popen):
        answer = lane_io.call(['/bin/sleep', '25'], deadline=0.5)
        found = [answer.reason, time.monotonic() - begun, len(lane_io._left)]
        if how == 'never':
            return found
        gate.set()
        for _ in range(500):
            if started and started[0].poll() is not None and started[0].stderr.closed:
                break
            time.sleep(0.02)
    lane_io.call(['/bin/true'])
    return found + [started[0].returncode, started[0].stdout.closed and started[0].stderr.closed, len(lane_io._left)]


@unittest.skipUnless(private.LINUX, 'needs /proc and a POSIX shell')
class PassTests(Look):
    """``look``: who is asked, in which order, and who is not."""

    def setUp(self):
        super().setUp()
        self.folder = self.scratch()
        self.sudo = self.fake_sudo(self.folder)
        # In place of tmux where no server matters: it records and lists one session.
        self.lister = self.script(self.folder, 'lister', "printf '%%s\\n' \"$*\" >> '%s/lister-calls'\necho '1 2 0 orc-x'\n"
                                  % self.folder)

    def look(self, users, processes, me=ME, **options):
        given = dict(sudo=self.sudo, tmux=self.lister)
        given.update(options)
        return lane_check.look(users, me, processes, **given)

    def words(self, user='lane1'):
        return lane_check.look_words(user, sudo=self.sudo, tmux=self.lister)

    def test_each_user_is_asked_once_and_the_checkers_own_lanes_need_no_sudo(self):
        hidden, found = self.look([('lane1', LANE), ('owner', ME), ('lane2', LANE + 1), ('lane1', LANE)], self.made_up()[0])
        self.assertFalse(hidden)
        self.assertEqual(['lane1', 'owner', 'lane2'], list(found))
        self.assertEqual([None] * 3, [look.reason for look in found.values()])
        self.assertEqual([' '.join(self.words(user)[1:]) for user in ('lane1', 'lane2')], self.sudo_calls(self.folder))
        self.assertEqual(3, len(Path(self.folder, 'lister-calls').read_text(encoding='utf-8').splitlines()))

    def test_no_second_call_is_stacked_on_one_that_is_left_over(self):
        for owner, real in ((0, 0), (0, ME), (ME, ME)):        # sudo before and after it became root, and our own
            with self.subTest(owner=owner, real=real):
                processes, _ = self.made_up([dict(pid=50, owner=owner, real=real, comm='sudo', words=self.words(), age=11)])
                before = len(self.sudo_calls(self.folder))
                _, found = self.look([('lane1', LANE), ('lane2', LANE + 1)], processes)
                self.assertEqual(('call-outstanding', None), (found['lane1'].reason, found['lane2'].reason))
                self.assertIsNone(found['lane1'].sessions)
                self.assertEqual([' '.join(self.words('lane2')[1:])], self.sudo_calls(self.folder)[before:])

    def test_only_the_exact_words_of_an_old_call_count(self):
        words = self.words()
        for row in (dict(words=words, age=9), dict(words=words[:-1]), dict(words=words + ['x']), dict(words=self.words('lane2')),
                    dict(words=[' '.join(words)])):
            processes, _ = self.made_up([dict(dict(pid=50, owner=0, comm='sudo'), **row)])
            self.assertFalse(processes.left_over(words, ME), row)
        processes, _ = self.made_up([dict(pid=50, owner=0, comm='sudo', words=words, age=11)])
        self.assertTrue(processes.left_over(words, ME))

    def test_the_same_words_from_another_user_are_not_call_outstanding(self):
        """Owner another user, real uid 0: only the owner rule can tell."""
        processes, _ = self.made_up([dict(pid=50, owner=OTHER, real=0, words=self.words())])
        self.assertFalse(processes.left_over(self.words(), ME))
        self.assertIsNone(self.look([('lane1', LANE)], processes)[1]['lane1'].reason)
        # And a real process with the same words, of this account, while the checker is somebody else. It is
        # ``cat``: its first file is a FIFO that nobody writes to, so it stays.
        words = ['/fake/sudo', '-n', '-u', 'lane1', '--', '/usr/bin/timeout', '-s', 'KILL', '8', self.lister, '-N', 'list-panes']
        os.mkfifo(os.path.join(self.folder, 'lane1'))
        child = subprocess.Popen(words, executable='/bin/cat', cwd=self.folder, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        real = lane_check.Processes()
        self.assertEqual(tuple(words), real.one(child.pid).words)
        self.assertTrue(real.left_over(words, os.getuid(), older_than=-1))
        self.assertIsNone(child.poll())
        if os.getuid() != 0:
            self.assertFalse(real.left_over(words, os.getuid() + 1, older_than=-1))

    def test_the_same_words_from_a_setuid_program_of_another_user_are_not_call_outstanding(self):
        """Owner 0, real uid another user's: only the real-uid rule can tell."""
        processes, _ = self.made_up([dict(pid=50, owner=0, real=OTHER, comm='su', words=self.words())])
        self.assertFalse(processes.left_over(self.words(), ME))
        self.assertIsNone(self.look([('lane1', LANE)], processes)[1]['lane1'].reason)

    def test_a_zombie_is_not_call_outstanding(self):
        processes, _ = self.made_up([dict(pid=50, owner=0, comm='sudo', words=self.words(), state='Z')])
        self.assertFalse(processes.left_over(self.words(), ME))
        self.assertIsNone(self.look([('lane1', LANE)], processes)[1]['lane1'].reason)

    def shown(self, processes):
        """hidden, the reason of a lane and of one of the checker's own, and how many sudo calls went out."""
        before = len(self.sudo_calls(self.folder))
        hidden, found = self.look([('lane1', LANE), ('owner', ME), ('lane2', LANE + 1)], processes)
        self.assertEqual(found['lane1'].reason, found['lane2'].reason)
        return hidden, found['lane1'].reason, found['owner'].reason, len(self.sudo_calls(self.folder)) - before

    def test_hidden_root_processes_are_proc_hidden_and_no_sudo_is_started(self):
        self.assertEqual((False, None, None, 2), self.shown(self.made_up()[0]))
        hidden = (True, 'proc-hidden', None, 0)                # the checker's own lanes need no sudo
        self.assertEqual(hidden, self.shown(self.made_up(first=False)[0]))          # hidepid=2: no folder
        processes, folder = self.made_up()                                         # hidepid=1: nothing in it
        for name in ('cmdline', 'status', 'stat'):
            Path(folder, '1', name).unlink()
        self.assertEqual(hidden, self.shown(processes))

    def test_the_preflight_reads_the_command_line_and_the_status_of_process_1(self):
        """B-1: either one alone is enough for proc-hidden, whether it is absent, shut or empty."""
        for name in ('cmdline', 'status'):
            for how in ('absent', 'shut', 'empty'):
                if how == 'shut' and os.geteuid() == 0:
                    continue
                with self.subTest(file=name, how=how):
                    processes, folder = self.made_up()
                    path = Path(folder, '1', name)
                    if how == 'absent':
                        path.unlink()
                    elif how == 'shut':
                        path.chmod(0)
                    else:
                        path.write_bytes(b'')
                    self.assertEqual((True, 'proc-hidden', None, 0), self.shown(processes))

    def test_no_call_starts_after_50_seconds(self):
        now = [100.0]

        def call(words):
            now[0] += 25.0
            return lane_io.Answer(None, 0, b'', b'')

        users = [('lane%d' % number, LANE + number) for number in range(1, 6)]
        _, found = self.look(users, self.made_up()[0], call=call, clock=lambda: now[0])
        self.assertEqual([None, None, None, 'pass-deadline', 'pass-deadline'], [look.reason for look in found.values()])

    def test_no_call_starts_when_the_scan_before_it_ends_after_50_seconds(self):
        """C-LIBN-S12-01: the scan for a leftover call reads all of /proc, and that takes time too."""
        for taken, reason, count in ((49.0, None, 1), (50.0, None, 1), (50.5, 'pass-deadline', 0)):
            with self.subTest(taken=taken):
                now, calls, processes = [100.0], [], self.made_up()[0]
                scan = processes.left_over

                def left_over(*arguments):
                    now[0] += taken
                    return scan(*arguments)

                def call(words):
                    calls.append(words)
                    return lane_io.Answer(None, 0, b'', b'')

                with mock.patch.object(processes, 'left_over', left_over):
                    _, found = self.look([('lane1', LANE)], processes, call=call, clock=lambda: now[0])
                self.assertEqual((reason, count), (found['lane1'].reason, len(calls)))

    def later_calls(self, processes, popen, users=('lane1',), **options):
        """The reasons of one more pass in this process, with ``popen`` in place of ``Popen``."""
        with mock.patch.object(lane_io.subprocess, 'Popen', popen):
            _, found = self.look([(user, LANE + number) for number, user in enumerate(users)], processes,
                                 call=lambda words: lane_io.call(words, **options))
        return [found[user].reason for user in users]

    def test_a_start_that_is_still_pending_is_call_outstanding(self):
        """C-LIBN-S12-R2-02: a start that never came back has no process yet, so /proc cannot show it."""
        gate, asked, real, processes = threading.Event(), [], subprocess.Popen, self.made_up()[0]
        self.addCleanup(gate.set)

        def popen(words, **options):
            asked.append(list(words))
            if list(words) == self.words():
                gate.wait()
            return real(['/bin/true'], **options)

        self.assertEqual(['call-timeout'], self.later_calls(processes, popen, deadline=0.3))
        self.assertEqual(['call-outstanding', None], self.later_calls(processes, popen, ('lane1', 'lane2'), deadline=3))
        self.assertEqual([self.words(), self.words('lane2')], asked)               # no second start for lane1
        gate.set()
        for _ in range(500):                                   # it clears once the start is over and its child gone
            reasons = self.later_calls(processes, popen)
            if reasons != ['call-outstanding']:
                break
            time.sleep(0.02)
        self.assertEqual([None], reasons)
        self.assertEqual(3, len(asked))

    def test_a_child_that_could_not_be_killed_is_call_outstanding(self):
        """The same for a child that did start: this check knows it at once, /proc only once it is old enough."""
        children, real, processes = [], subprocess.Popen, self.made_up()[0]

        def popen(words, **options):
            children.append(real(['/bin/sleep', '25'] if not children else ['/bin/true'], **options))
            return children[-1]

        def refused(pid, number):
            raise PermissionError(1, 'not yours')

        self.assertEqual(['call-timeout'], self.later_calls(processes, popen, deadline=0.3, kill=refused))
        self.addCleanup(children[0].wait)
        self.addCleanup(children[0].kill)
        self.assertEqual(['call-outstanding'], self.later_calls(processes, popen, deadline=3))
        self.assertEqual(1, len(children))
        children[0].kill()
        children[0].wait()
        self.assertEqual([None], self.later_calls(processes, popen))

    def test_the_check_does_not_pass_on_the_tmux_variables(self):
        with mock.patch.dict(os.environ, {'TMUX': '/elsewhere/default,1,0', 'TMUX_TMPDIR': '/elsewhere', 'SECRET_WORD': 'x'}):
            _, found = self.look([('lane1', LANE)], self.made_up()[0])
        self.assertIsNone(found['lane1'].reason)
        names = {line.partition('=')[0] for line in Path(self.folder, 'sudo-env').read_text(encoding='utf-8').splitlines()}
        self.assertFalse(names & {'TMUX', 'TMUX_TMPDIR', 'SECRET_WORD'}, names)
        self.assertIn('LC_ALL', names)


class JudgeTests(Look):
    """Is an agent there? Over made-up process lists."""

    def verdict(self, processes, panes=((10, False),), agents=('codex',), gap=60, hidden=False, uid=LANE):
        table = {}
        for row in processes:
            row = dict(dict(owner=LANE, parent=1, state='S', age=500, comm='x', words=()), **row)
            table[row['pid']] = lane_check.Process(row['pid'], row['owner'], row['parent'], row['state'], 1000.0 - row['age'],
                                                   row['comm'], tuple(row['words']))
        return lane_check.judge(self.session(*panes), uid, ME, agents, gap, table, 1000.0, hidden)

    SHELL = dict(pid=10, comm='bash', words=('/bin/bash', '/x/run-codex.sh'))

    def test_a_session_whose_agent_is_gone_is_stale(self):
        agent = dict(pid=12, parent=11, comm='codex', words=('codex',))
        between = dict(pid=11, parent=10, comm='bash', words=('bash',), age=70)
        found = self.verdict([self.SHELL, between, agent])
        self.assertEqual(('agent', 1, 70), (found.word, found.panes, min(found.youngest, 70)))
        found = self.verdict([self.SHELL, between])
        self.assertEqual(('stale', 1, 70), (found.word, found.panes, found.youngest))
        self.assertEqual('stale', self.verdict([self.SHELL, dict(agent, parent=1)]).word)    # not in this session

    def test_a_run_script_between_two_agents_is_not_stale(self):
        pause = dict(pid=11, parent=10, comm='sleep', words=('sleep', '30'), age=5)
        found = self.verdict([self.SHELL, pause])
        self.assertEqual(('quiet', 5), (found.word, found.youngest))
        self.assertEqual('quiet', self.verdict([self.SHELL, dict(pause, age=60)]).word)
        self.assertEqual('stale', self.verdict([self.SHELL, dict(pause, age=60.5)]).word)
        self.assertEqual('quiet', self.verdict([self.SHELL], gap=3600).word)
        self.assertEqual('stale', self.verdict([self.SHELL, pause], gap=0).word)

    def test_a_zombie_agent_is_stale(self):
        zombie = dict(pid=11, parent=10, comm='codex', state='Z', age=1)
        found = self.verdict([self.SHELL, zombie])
        self.assertEqual(('stale', 500), (found.word, found.youngest))
        self.assertEqual('stale', self.verdict([dict(self.SHELL, comm='codex', state='Z', age=1)]).word)

    def test_a_process_without_a_state_is_no_zombie(self):
        """A-LIBN-S12-04."""
        for state, dead in (('', False), ('ZX', False), ('S', False), ('Z', True), ('X', True)):
            with self.subTest(state=state):
                self.assertIs(dead, lane_check.Process(1, LANE, 0, state, 0.0, 'codex', ()).zombie)

    def test_a_process_of_another_user_is_not_the_lanes_agent(self):
        """The server is the lane user's own and may say any number."""
        foreign = dict(pid=20, owner=OTHER, comm='codex', words=('codex',))
        self.assertEqual(('stale', None), (self.verdict([foreign], panes=((20, False),)).word,
                                           self.verdict([foreign], panes=((20, False),)).youngest))
        self.assertEqual('stale', self.verdict([self.SHELL, dict(foreign, parent=10, age=1)]).word)
        # A process of root in between does not hide the lane's own agent below it.
        self.assertEqual('agent', self.verdict([self.SHELL, dict(pid=11, parent=10, owner=0, comm='sudo'),
                                                dict(pid=12, parent=11, comm='codex')]).word)
        # And below a pane that is somebody else's nothing is looked for.
        self.assertEqual('stale', self.verdict([foreign, dict(pid=21, parent=20, comm='codex')], panes=((20, False),)).word)

    def test_a_pane_that_is_dead_or_gone_is_stale_at_once(self):
        found = self.verdict([], panes=((10, False), (11, True)))
        self.assertEqual(('stale', 2, None), (found.word, found.panes, found.youngest))
        young = dict(self.SHELL, age=1)
        self.assertEqual('quiet', self.verdict([young]).word)
        self.assertEqual('stale', self.verdict([young], panes=((10, True),)).word)       # its number is used again
        self.assertEqual('stale', self.verdict([young], panes=((10, False), (99, False))).word)
        # An agent in another pane is still an agent in this session.
        self.assertEqual('agent', self.verdict([dict(pid=10, comm='codex')], panes=((99, True), (10, False))).word)

    def test_hidden_processes_are_cannot_check_not_stale(self):
        self.assertEqual('proc-hidden', self.verdict([], hidden=True).word)
        self.assertEqual('stale', self.verdict([], hidden=True, uid=ME).word)            # the checker sees its own
        self.assertEqual('stale', self.verdict([]).word)

    def test_a_session_that_has_no_agent_is_not_judged(self):
        self.assertEqual('not-judged', self.verdict([], agents=('none',)).word)

    def test_without_names_anything_but_a_shell_sleep_or_timeout_counts(self):
        for comm, words, word in (('bash', ('-bash',), 'stale'), ('sleep', ('sleep', '5'), 'stale'), ('timeout', (), 'stale'),
                                  ('run-codex.sh', ('/bin/bash', '/x/run-codex.sh'), 'stale'), ('zsh', ('zsh',), 'stale'),
                                  ('sh', ('/bin/sh', '-c', 'x'), 'stale'), ('codex', ('codex',), 'agent'),
                                  ('node', ('node', '/x/y.js'), 'agent'), ('vim', ('vim',), 'agent')):
            with self.subTest(comm=comm):
                self.assertEqual(word, self.verdict([dict(pid=10, comm=comm, words=words)], agents=None).word)

    def test_a_process_tree_that_goes_round_ends(self):
        self.assertEqual('stale', self.verdict([dict(self.SHELL, parent=11), dict(pid=11, parent=10, comm='bash')]).word)

    def agent(self, line, comm='x', agents=('codex', 'agy')):
        process = lane_check.Process(1, LANE, 0, 'S', 0.0, comm, tuple(line.split()))
        return lane_check.is_agent(process, agents)

    def test_an_agent_behind_a_versioned_python_env_or_uv_is_seen(self):
        for line in ('codex', '/opt/x/codex resume', 'node /home/lane1/.local/bin/codex', 'node --no-warnings /x/codex',
                     'python3.11 -u /x/agy', 'python3.13 -m agy', 'python /x/agy', 'python2 /x/agy', '/usr/bin/python3 -I /x/agy',
                     'env -i A=1 node /x/codex', 'env A=1 codex', 'env -u HOME codex', '/usr/bin/env python3.12 -m agy',
                     'uv run --with rich agy', 'uvx agy', 'uvx --from x agy', 'bun /x/codex', 'env env codex'):
            with self.subTest(line=line):
                self.assertTrue(self.agent(line))

    def test_a_program_that_only_mentions_the_agent_is_not_one(self):
        for line in ('python3 lane.py codex', 'bash -c codex', 'vim codex', 'python3 -c codex', 'python3 -m', 'env', 'env A=codex',
                     'node', 'node --title=codex', 'tail -f codex', 'uv 1 2 3 4 5 6 7 8 codex', 'codexpc', '/x/codex/run',
                     'python3x /x/codex', ''):
            with self.subTest(line=line):
                self.assertFalse(self.agent(line))

    def test_the_kernel_cuts_the_name_to_15_characters(self):
        self.assertTrue(self.agent('', comm='a-very-long-age', agents=('a-very-long-agent-name',)))
        self.assertFalse(self.agent('', comm='a-very-long-ag', agents=('a-very-long-agent-name',)))
        self.assertTrue(self.agent('', comm='codex'))

    def test_a_long_chain_of_wrappers_ends(self):
        self.assertTrue(self.agent('env ' * 2000 + 'codex'))


@unittest.skipUnless(private.LINUX, 'needs /proc')
class ProcTests(Look):
    def test_a_made_up_tree_is_read(self):
        processes, folder = self.made_up([dict(pid=7, owner=LANE, parent=3, comm='tmux: (server) x', words=['a', '', 'b c'],
                                               state='R', age=12.5)])
        Path(folder, '8').mkdir()                              # one that went away while it was read
        table = processes.all()
        self.assertEqual({1, 7}, set(table))
        found = table[7]
        self.assertEqual((7, LANE, 3, 'R', 987.5, 'tmux: (server) x', ('a', '', 'b c')),
                         (found.pid, found.owner, found.parent, found.state, found.started, found.comm, found.words))
        self.assertEqual((LANE, None, 1000.0), (processes.real_uid(7), processes.real_uid(8), processes.uptime()))

    def test_the_real_list_shows_a_child_its_age_and_that_it_is_a_zombie(self):
        processes = lane_check.Processes()
        child = subprocess.Popen(['/bin/sleep', '60'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        found = processes.all()[child.pid]
        self.assertEqual((os.getuid(), os.getpid(), 'sleep', ('/bin/sleep', '60'), False),
                         (found.owner, found.parent, found.comm, found.words, found.zombie))
        self.assertTrue(-1 < processes.uptime() - found.started < 30)
        self.assertEqual(os.getuid(), processes.real_uid(child.pid))
        child.kill()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        self.assertTrue(processes.one(child.pid).zombie)


@unittest.skipUnless(private.HAVE_TMUX, 'tmux is not installed')
class PrivateServerTests(Look):
    """The real tmux, on a private server only."""

    def setUp(self):
        super().setUp()
        self.folder = self.scratch()
        self.tmux = private.PrivateTmux(self.folder)
        self.sudo = self.fake_sudo(self.folder)
        self.addCleanup(self.tmux.stop)
        self.processes, _ = self.made_up()

    def look(self, uid=LANE, me=ME):
        _, found = lane_check.look([('lane1', uid)], me, self.processes, sudo=self.sudo, tmux=self.tmux.path)
        return found['lane1']

    def start(self, name, *words):
        code, _, err = self.tmux.run('new-session', '-d', '-s', name, '-x', '80', '-y', '20', '--', *words)
        self.assertEqual(0, code, err)

    def state(self):
        return self.tmux.run('list-panes', '-a', '-F', '#{session_name} #{session_created} #{session_activity} '
                             '#{session_attached} #{pane_pid} #{pane_dead} #{history_size} #{window_activity}')

    def test_no_server_is_a_fact_before_and_after_one_ran(self):
        self.assertEqual((None, []), (self.look().reason, self.look().sessions))
        self.assertFalse([path for path in Path(self.folder).glob('tmux-*/*')])          # and none was started
        self.start('orc-lane1', '/bin/sleep', '60')
        self.assertEqual([b'orc-lane1'], [session.name for session in self.look().sessions])
        self.tmux.stop()
        self.assertEqual((None, []), (self.look().reason, self.look().sessions))

    def test_the_check_changes_nothing_on_a_private_server_and_runs_no_launcher(self):
        ran = os.path.join(self.folder, 'launcher-ran')
        self.script(self.folder, 'orc-lane2.sh', "touch '%s'\n" % ran)
        self.start('orc-lane1', '/bin/sleep', '60')
        before, calls = self.state(), len(self.tmux.calls())
        self.assertEqual(0, before[0])
        for me in (ME, LANE):                                  # behind sudo, and on the checker's own route
            self.assertEqual([b'orc-lane1'], [session.name for session in self.look(me=me).sessions])
        used = self.tmux.calls()[calls:]
        self.assertEqual(before, self.state())
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(['-N list-panes -a -F ' + lane_check.PANES] * 2, used)
        self.assertEqual(1, len(self.sudo_calls(self.folder)))

    def test_a_live_agent_and_a_dead_pane_are_told_apart(self):
        self.start('orc-live', '/bin/sleep', '60')
        self.assertEqual(0, self.tmux.run('set-option', '-g', 'remain-on-exit', 'on')[0])
        self.start('orc-dead', '/bin/true')
        real = lane_check.Processes()
        for _ in range(200):
            sessions = {session.shown: session for session in self.look().sessions}
            if sessions['orc-dead'].panes[0][1]:
                break
            time.sleep(0.02)
        table, now, me = real.all(), real.uptime(), os.getuid()
        self.assertEqual({'orc-live': 'agent', 'orc-dead': 'stale'}, {
            name: lane_check.judge(session, me, me, ('sleep',), 60, table, now).word for name, session in sessions.items()})

    def test_odd_names_of_a_real_server_are_one_line_each(self):
        for name in ('a\tb', 'x\ny z', 'q"uote'):
            self.start(name, '/bin/sleep', '60')
        sessions = self.look().sessions
        self.assertEqual(3, len(sessions))
        for session in sessions:
            self.assertRegex(session.shown, r'\A[ -~]{1,64}\Z')


@unittest.skipUnless(private.HAVE_TMUX, 'tmux is not installed')
class WholeModuleTests(unittest.TestCase):
    def test_no_tmux_call_of_the_module_goes_out_without_a_private_server(self):
        folder = tempfile.mkdtemp(prefix='libn-')
        self.addCleanup(shutil.rmtree, folder, True)
        report = private.run_module_guarded(__file__, folder)
        self.assertGreater(report['ran'], 30, report['said'])
        self.assertEqual([], report['stopped'])
        self.assertEqual([], report['bad'], report['said'])
        self.assertGreater(len(report['wrapped']), 0)
        for line in report['wrapped']:
            self.assertRegex(line, r'\Aexec /usr/bin/tmux -f /dev/null -L [a-z]+ "\$@"\Z')

    def test_the_guard_stops_a_bare_tmux_however_it_is_called(self):
        """In a child of its own, so that the refusals here are not in the report above."""
        self.assertEqual([4, 0, 'no such file'], private.in_child('test_lane_check_look_libn', 'bare_calls', 60))


def bare_calls():
    """[how many were stopped, how many ran, what a harmless name gives]. ``--none`` would do nothing anyway."""
    ran = 0
    before = len(private.GUARD['stopped'])
    for words in (['tmux', '--none'], ['/usr/bin/tmux', '--none'], ['/usr/bin/timeout', '1', 'tmux', '--none'],
                  ['/bin/sh', '-c', 'true; /usr/bin/tmux --none']):
        try:
            subprocess.call(words, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ran += 1
        except private.RealTmux:
            pass
    try:
        subprocess.call(['/nonexistent/private-tmux'])
        other = 'ran'
    except FileNotFoundError:
        other = 'no such file'
    return [len(private.GUARD['stopped']) - before, ran, other]


class SourceTests(Look):
    MINE = ('tools/lanecheck/lane_check.py', 'tools/lanecheck/lane_io.py', 'tests/test_lane_check_look_libn.py')

    def tree(self, name):
        return ast.parse((KIT / name).read_text(encoding='utf-8'), feature_version=(3, 6 if name.startswith('tools') else 10))

    def names(self, name):
        """Every dotted name in the file, and every module it imports."""
        found = []
        for node in ast.walk(self.tree(name)):
            if isinstance(node, ast.Attribute):
                found.append(ast.unparse(node))
            elif isinstance(node, ast.Import):
                found.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.append(node.module)
        return found

    def test_the_check_can_neither_kill_nor_launch(self):
        names = self.names(self.MINE[0])
        self.assertFalse([name for name in names if re.search(r'\bkill|\bsignal\b|subprocess|lane_launcher|Popen|os\.(system|exec|spawn)',
                                                              name)], names)
        text = (KIT / self.MINE[0]).read_text(encoding='utf-8')
        for word in ('send-keys', 'capture-pane', 'attach', 'new-session', 'kill-session', 'kill-server', 'display-message'):
            self.assertNotIn("'%s'" % word, text)
        self.assertEqual(1, text.count("'list-panes'"))

    def test_the_only_kill_is_of_the_child_the_call_started(self):
        kills = [ast.unparse(node) for node in ast.walk(self.tree(self.MINE[1])) if isinstance(node, ast.Call)
                 and re.search(r'kill', ast.unparse(node.func))]
        self.assertEqual(['kill(child.pid, signal.SIGKILL)'], kills)

    def test_the_wall_clock_is_not_read(self):
        for name in self.MINE[:2]:
            self.assertFalse([one for one in self.names(name) if one in ('time.time', 'time.time_ns', 'datetime')], name)

    def test_no_module_level_import_is_posix_only(self):
        for name in self.MINE:
            for node in self.tree(name).body:
                modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) else []
                self.assertFalse({module.split('.')[0] for module in modules} & POSIX_ONLY, (name, modules))

    def test_the_files_import_where_the_posix_modules_are_missing(self):
        code = ('import sys\n'
                'for name in ("fcntl", "pwd", "grp", "pty", "termios", "resource"):\n    sys.modules[name] = None\n'
                'sys.path[:0] = sys.argv[1:3]\n'
                'import lane_io, lane_check, test_lane_check_look_libn\nprint("imported")\n')
        done = subprocess.run([sys.executable, '-c', code, str(private.FOLDER), str(KIT / 'tests')], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(b'imported', done.stdout.strip(), done.stderr.decode('utf-8', 'replace')[-600:])

    def test_the_files_compile_without_a_deprecation_warning(self):
        folder = self.scratch()
        for name in self.MINE:
            with warnings.catch_warnings():
                warnings.simplefilter('error', DeprecationWarning)
                py_compile.compile(str(KIT / name), cfile=os.path.join(folder, 'x.pyc'), doraise=True)

    def test_an_old_interpreter_is_told_so_before_anything_else(self):
        """tests/test_old_interpreter.py looks at the root and tools/ only; the same rules hold here."""
        body = self.tree(self.MINE[0]).body
        self.assertIsInstance(body[1], ast.Import)
        self.assertEqual(['sys'], [alias.name for alias in body[1].names])
        self.assertEqual('sys.version_info < (3, 10)', ast.unparse(body[2].test))
        code = ('import collections, runpy, sys\n'
                'sys.version_info = collections.namedtuple("v", "major minor micro releaselevel serial")(3, 6, 8, "final", 0)\n'
                'runpy.run_path(sys.argv[1], run_name="__main__")\n')
        done = subprocess.run([sys.executable, '-c', code, str(KIT / self.MINE[0])], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        said = done.stderr.decode('utf-8')
        self.assertEqual((2, b'', 1), (done.returncode, done.stdout, len(said.strip().splitlines())), said)
        self.assertTrue(said.startswith('lane_check.py needs Python 3.10 or newer and was started with Python 3.6.8 ('), said)
        self.assertIn('Nothing was carried out. Run it with Python 3.10 or newer.', said)

    def test_the_program_finds_its_libraries_when_it_is_copied_and_run_isolated(self):
        """``python3 -I`` leaves the program's folder out of the path. Until it has findings it must not say 0."""
        folder = self.scratch()
        for name in ('lane_check.py', 'lane_io.py'):
            shutil.copy(str(private.FOLDER / name), folder)
        done = subprocess.run([sys.executable, '-I', os.path.join(folder, 'lane_check.py')], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        self.assertEqual((2, b''), (done.returncode, done.stdout), done.stderr)
        self.assertIn(b'Nothing was checked.', done.stderr)
        self.assertNotIn(b'Traceback', done.stderr)


if __name__ == '__main__':
    if private.CHILD_FLAG in sys.argv:
        private.child_main(sys.modules['__main__'], WHOLE)
    else:
        unittest.main()
