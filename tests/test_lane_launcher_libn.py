"""Making the launcher of a lane, and starting a lane from it (kittrial-libn S5).

The program's own ``main`` runs over the temporary host of the findings tests. A script stands in for sudo and
another for tmux; each writes down what it was given. Only the tests of ``PrivateServerTests`` use the real tmux,
through the wrapper of ``lane_private_tmux_libn``. The commands with the real paths are compared, never run.
"""
import ast
import contextlib
import errno
import inspect
import io
import os
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane_private_tmux_libn as private  # noqa: E402
import test_lane_check_findings_libn as findings  # noqa: E402

lane_io, NO_IO = private.load('lane_io')
lane_register, NO_REGISTER = private.load('lane_register')
lane_check, NO_CHECK = private.load('lane_check')
lane_launcher, NO_LAUNCHER = private.load('lane_launcher')

KIT = private.KIT
PROGRAM = private.FOLDER / 'lane_launcher.py'
OWNER, LANE1, LANE2, PERSON = findings.OWNER, findings.LANE1, findings.LANE2, findings.PERSON
POSIX_ONLY = {'fcntl', 'pwd', 'grp', 'pty', 'tty', 'termios', 'resource', 'syslog', 'crypt', 'posix'}
WHOLE = 'test_no_tmux_call_of_the_module_goes_out_without_a_private_server'

setUpModule = private.guard_on
tearDownModule = private.guard_off


class Launch(findings.Host):
    """``make`` and ``start`` run ``main`` and give its exit code; what it said is kept in ``self``."""

    def setUp(self):
        super().setUp()
        self.assertIsNotNone(lane_launcher, NO_LAUNCHER)
        self.has(lane_launcher, 'main', 'make', 'start_lane', 'route', 'ask_words', 'start_words')
        self.up = self.fakes + '/up'
        os.mkdir(self.up)
        self.lane_sudo = self.script(self.fakes, 'lane-sudo', "printf '%%s\\n' \"$*\" >> '%s/lane-sudo-calls'\nshift 5\nexec \"$@\"\n"
                                     % self.fakes)
        # Knows the sessions that are files in ``up``. A file say-COMMAND holds another answer for one command.
        self.lane_tmux = self.script(self.fakes, 'lane-tmux', '''cd '%s' || exit 9
printf '%%s\\n' "$*" >> lane-tmux-calls
env >> "env-$1"
if [ -e "say-$1" ]; then . "./say-$1"; fi
case "$1" in
has-session) name="${3#=}"; [ -e "up/$name" ] || { echo "can't find session: $name" >&2; exit 1; } ;;
new-session) : > "up/$4" ;;
*) exit 9 ;;
esac
''' % self.fakes)

    def program(self, command, rows, user, session, *arguments, **options):
        if rows is not None:
            Path(self.register).write_text(rows, encoding='utf-8')
            os.chmod(self.register, 0o644)
        given = dict(ids=(OWNER, OWNER), host='box', accounts=self.accounts, login_defs=self.login_defs, start=self.base,
                     owner_of=self.owner_of)
        if command == 'start':
            given.update(sudo=self.lane_sudo, tmux=self.lane_tmux, keyboard=io.StringIO(session + '\n'), screen=io.StringIO())
        given.update(options)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                code = lane_launcher.main([command, '--script-root', self.scripts, '--user', user, '--session', session]
                                          + list(arguments), out=out, **given)
            except SystemExit as end:                          # how argparse refuses
                code = end.code
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def make(self, rows, user='lane1', session='orc-lane1', *arguments, **options):
        return self.program('make', rows, user, session, *arguments, **options)

    def start(self, rows, user='lane1', session='orc-lane1', *arguments, **options):
        return self.program('start', rows, user, session, *arguments, **options)

    def at_a_terminal(self, rows, typed, user='lane1', session='orc-lane1', **options):
        """``start`` by a person who types ``typed`` (bytes) at a real terminal; ``self.shown`` is all that they saw.

        What the program writes reaches the person's side a moment later, so one read may miss it. It is read to its
        end: EIO, or b'', once the program's side is closed, and never for more than five seconds."""
        import pty
        import select
        import time
        person, program = pty.openpty()
        self.addCleanup(os.close, person)
        os.write(person, typed)
        with open(program, 'r', encoding='utf-8') as keyboard, open(os.dup(program), 'w', encoding='utf-8') as screen:
            code = self.start(rows, user, session, **dict(dict(keyboard=keyboard, screen=screen), **options))
        shown, end = b'', time.monotonic() + 5
        while select.select([person], [], [], max(0, end - time.monotonic()))[0]:
            try:
                piece = os.read(person, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                break
            if not piece:
                break
            shown += piece
        self.shown = shown.decode('utf-8', 'replace')
        return code

    def kept(self, name):
        path = Path(self.fakes, name)
        return path.read_text(encoding='utf-8').splitlines() if path.exists() else []

    def started(self):
        """The sessions ``new-session`` was called for."""
        return [line.split()[3] for line in self.kept('lane-tmux-calls') if line.startswith('new-session ')]

    def refused(self, code, *parts):
        """One line, exit 2, and nothing was started."""
        self.assertEqual((2, []), (code, self.started()), self.err)
        self.assertEqual(('', 1), (self.out, len(self.err.splitlines())), self.err)
        for part in parts:
            self.assertIn(part, self.err)

    def one_change(self, rows, field, value=None):
        return re.sub(r' %s=\S+' % field, '' if value is None else ' %s=%s' % (field, value), rows)


class MakeTests(Launch):
    def path(self, session='orc-lane1'):
        return os.path.join(self.launch, session + '.sh')

    def test_make_writes_exactly_the_text_of_the_row_and_starts_nothing(self):
        rows = self.row('lane1', 'orc-lane1', made=False)
        for umask in (0o000, 0o077, 0o777):
            before = os.umask(umask)
            try:
                code = self.make(rows)
            finally:
                os.umask(before)
            self.assertEqual((0, 'made %s\n' % self.path(), ''), (code, self.out, self.err))
            self.assertEqual(0o700, os.stat(self.path()).st_mode & 0o7777)
            self.assertEqual(self.text('lane1', 'orc-lane1'), Path(self.path()).read_text(encoding='utf-8'))
        self.assertEqual(['orc-lane1.sh'], os.listdir(self.launch))
        self.assertEqual([], self.kept('lane-tmux-calls') + self.kept('lane-sudo-calls'))
        self.assertEqual(['MISSING'], [one.word for one in self.check(rows)])                  # and no NO-LAUNCHER

    def test_make_leaves_a_hand_written_script_alone(self):
        rows, path = self.row('lane1', 'orc-lane1', made=False), self.path()
        other = self.text('lane1', 'orc-other')
        for content in ('#!/bin/sh\nexec codex\n', '', other, '#!/bin/sh\n', 'x' * (lane_io.LIMIT + 1),
                        '\n' + self.text('lane1', 'orc-lane1')):
            with self.subTest(content=content[:30]):
                self.file(os.path.relpath(path, self.base), content, 0o755)
                self.refused(self.make(rows), path, 'left alone')
                self.assertEqual(content, Path(path).read_text(encoding='utf-8'))
                self.assertEqual(0o755, os.stat(path).st_mode & 0o7777)
        os.unlink(path)
        target = self.file('elsewhere.sh', self.text('lane1', 'orc-lane1'))
        for make in (lambda: os.symlink(target, path), lambda: os.mkfifo(path)):
            make()
            before = os.lstat(path)
            self.refused(self.make(rows), path, 'left alone')
            self.assertEqual((before.st_ino, before.st_mode), (os.lstat(path).st_ino, os.lstat(path).st_mode))
            os.unlink(path)
        self.assertEqual([], os.listdir(self.launch))

    def test_make_replaces_a_launcher_it_made_from_this_row_before(self):
        rows, path = self.row('lane1', 'orc-lane1', made=False), self.path()
        old = lane_register.launcher_text(self.home, 'lane1', 'orc-lane1', ('/an/older/root',))
        self.file(os.path.relpath(path, self.base), old, 0o775)
        self.assertEqual(0, self.make(rows), self.err)
        self.assertEqual(self.text('lane1', 'orc-lane1'), Path(path).read_text(encoding='utf-8'))
        self.assertEqual(0o700, os.stat(path).st_mode & 0o7777)

    def test_a_row_that_does_not_say_bypass_gets_no_launcher(self):
        """Unknown is not "no": the lane is neither given a launcher nor started from one it had."""
        rows = self.one_change(self.row('lane1', 'orc-lane1', made=False), 'bypass')
        self.refused(self.make(rows), 'lane1 orc-lane1', 'no launcher was made', 'no bypass=')
        self.assertEqual([], os.listdir(self.launch))
        self.refused(self.start(rows), 'not started', 'no bypass=')
        self.refused(self.at_a_terminal(rows, b'orc-lane1\n'), 'no bypass=')

    def test_make_and_start_name_what_is_wrong_with_the_row(self):
        whole = self.row('lane1', 'orc-lane1', made=False)
        cases = [(self.one_change(whole, field), 'no %s=' % field) for field in ('host', 'boot', 'agent', 'launcher', 'run', 'role')]
        cases += [('', 'no row'), ('lane2 orc-lane1\nlane1 orc-lane2\n', 'no row'), (self.one_change(whole, 'host', 'other'), 'line 1 is other-host'),
                  (self.one_change(whole, 'boot', 'perhaps'), 'line 1: bad-value boot'),
                  (whole.rstrip() + ' colour=red\n', 'line 1: unknown-key colour'),
                  (whole + 'lane1 orc-lane1\n', 'line 2: duplicate-row'),
                  (self.one_change(whole, 'run', '/bin/true'), 'line 1: outside-folder run'),
                  (self.one_change(whole, 'launcher', '/tmp/x.sh'), 'line 1: outside-folder launcher'),
                  (self.one_change(whole, 'role', self.scripts + '/gone'), 'line 1: no-such-file role')]
        for rows, said in cases:
            with self.subTest(said=said):
                self.refused(self.make(rows), 'no launcher was made', said)
                self.refused(self.start(rows), 'not started', said)
        self.refused(self.start('root orc-x\n', 'root', 'orc-x'), 'line 1 is root-user')
        self.assertEqual([], os.listdir(self.launch))
        self.assertEqual(0, self.make(whole + 'lane1 orc-lane1 host=other\n'), self.err)       # that is no second row

    def test_a_register_that_cannot_be_used_is_said(self):
        rows = self.row('lane1', 'orc-lane1')
        self.assertEqual(0, self.start(rows), self.err)
        Path(self.fakes, 'lane-tmux-calls').unlink()
        os.chmod(self.register, 0o664)
        self.refused(self.start(None), self.register, 'unsafe-file')
        os.unlink(self.register)
        self.refused(self.start(None), self.register, 'no-such-file')
        self.refused(self.make(None), self.register, 'no-such-file')

    def test_make_writes_only_into_a_launcher_folder_that_is_there_and_safe(self):
        rows = self.row('lane1', 'orc-lane1', made=False)
        os.chmod(self.launch, 0o770)
        self.refused(self.make(rows), self.launch, 'unsafe-folder')
        self.assertEqual([], os.listdir(self.launch))
        os.rmdir(self.launch)
        self.refused(self.make(rows), self.launch, 'parent-missing')
        self.assertFalse(os.path.exists(self.launch))
        elsewhere = self.folder('elsewhere')
        os.symlink(elsewhere, self.launch)
        self.refused(self.make(rows), self.launch, 'symlink')
        self.assertEqual([], os.listdir(elsewhere))

    def test_a_write_that_fails_leaves_the_old_launcher_and_nothing_else(self):
        rows = self.row('lane1', 'orc-lane1')
        for name in ('fsync', 'rename'):
            with mock.patch.object(lane_launcher.os, name, side_effect=OSError(28, 'No space left on device')):
                self.refused(self.make(rows), 'no launcher was made', 'No space left')
            self.assertEqual(['orc-lane1.sh'], os.listdir(self.launch))
        self.assertEqual(self.text('lane1', 'orc-lane1'), Path(self.path()).read_text(encoding='utf-8'))

    def test_two_rows_that_name_one_launcher_get_none(self):
        """A-LIBN-S5-03. The second line of a launcher names the session and not the user, so one would replace the other."""
        rows = self.row('lane1', 'orc-same', made=False) + self.row('lane2', 'orc-same', made=False)
        for user in ('lane1', 'lane2'):
            with self.subTest(user=user):
                self.refused(self.make(rows, user, 'orc-same'), user + ' orc-same', 'no launcher was made', 'duplicate-launcher')
                self.refused(self.start(rows, user, 'orc-same'), 'not started', 'duplicate-launcher')
        self.assertEqual([], os.listdir(self.launch))
        found = self.check(rows)
        self.assertEqual([(1, 'duplicate-launcher'), (2, 'duplicate-launcher')], [one.row_problem for one in found if one.row_problem])
        self.assertEqual(['box lane-register.txt line %d: duplicate-launcher (lane%d orc-same, launcher)' % (line, line) for line in (1, 2)],
                         self.said('CANNOT-CHECK'))
        self.assertEqual([('NO-LAUNCHER', 'lane1', 'orc-same'), ('NO-LAUNCHER', 'lane2', 'orc-same')], self.told(found, 'NO-LAUNCHER'))
        self.assertEqual([{'state': 'none'}] * 2, [one.evidence for one in found if one.word == 'NO-LAUNCHER'])     # a bad field is absent
        self.assertEqual(2, len(self.told(found, 'MISSING')))                                  # both lanes are still judged

    def test_every_row_that_names_the_launcher_is_at_fault_and_no_other_row(self):
        shared = self.path('orc-a')
        rows = [self.row('lane1', 'orc-a', made=False), self.row('lane1', 'orc-b', made=False),
                self.one_change(self.row('lane1', 'orc-c', made=False), 'launcher', shared),
                self.one_change(self.row('lane2', 'orc-d', made=False), 'launcher', shared)]
        self.assertEqual([(line, 'duplicate-launcher', 'launcher') for line in (1, 3, 4)],
                         [(one.line, one.word, one.field) for one in self.load(''.join(rows)).problems])
        self.assertEqual(0, self.make(''.join(rows), 'lane1', 'orc-b'), self.err)
        elsewhere = self.one_change(rows[3], 'host', 'other')  # the same path on another host is another file
        self.assertEqual(['other-host'], [one.word for one in self.load(rows[0] + elsewhere).problems])
        self.assertEqual(0, self.make(rows[0] + elsewhere, 'lane1', 'orc-a'), self.err)

    def test_the_launcher_folder_is_synced_after_the_rename(self):
        """A-LIBN-S5-03. Without it a crash of the host can bring the old launcher back."""
        rows, real, synced = self.row('lane1', 'orc-lane1', made=False), os.fsync, []

        def fsync(fd):
            info = os.fstat(fd)
            synced.append((stat.S_ISDIR(info.st_mode), info.st_ino, os.listdir(self.launch)))
            real(fd)

        with mock.patch.object(lane_launcher.os, 'fsync', fsync):
            self.assertEqual(0, self.make(rows), self.err)
        self.assertEqual([(True, os.stat(self.launch).st_ino, ['orc-lane1.sh'])], [one for one in synced if one[0]])
        self.assertFalse(synced[0][0])                         # the file itself first

    def test_a_folder_that_cannot_be_synced_is_not_called_no_launcher(self):
        rows, real = self.row('lane1', 'orc-lane1', made=False), os.fsync

        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, 'Input/output error')
            real(fd)

        with mock.patch.object(lane_launcher.os, 'fsync', fsync):
            self.assertEqual((1, ''), (self.make(rows), self.out), self.err)
        self.assertEqual(1, len(self.err.splitlines()))
        self.assertIn('orc-lane1.sh was written', self.err)
        self.assertNotIn('no launcher was made', self.err)
        self.assertEqual(['orc-lane1.sh'], os.listdir(self.launch))
        self.assertEqual(self.text('lane1', 'orc-lane1'), Path(self.path()).read_text(encoding='utf-8'))

    def test_a_path_in_an_error_cannot_reach_the_terminal_raw(self):
        """A-LIBN-S5-02. The home of the owner comes from the account database and may hold anything."""
        def said(code, *parts):
            self.refused(code, *parts)
            self.assertRegex(self.err, r'\A[ -~]+\n\Z')

        self.accounts.entries['owner'] = (OWNER, self.folder('home/own\x1b[2J\ner'))
        for command in (self.make, self.start):
            with self.subTest(command=command.__name__):
                said(command(None), 'own?[2J?er/lane-register.txt', 'no-such-file')           # lane_io.Refused
                self.file('home/own\x1b[2J\ner/lane-register.txt', 'lane1 orc-lane1\n', 0o664)
                said(command(None), 'own?[2J?er/lane-register.txt', 'unsafe-file')            # lane_register.Unreadable
                os.unlink(self.base + '/home/own\x1b[2J\ner/lane-register.txt')
        self.accounts.entries['owner'] = (OWNER, self.home)
        with mock.patch.object(lane_launcher.os, 'rename', side_effect=OSError(28, 'No space\x1b[2J\nleft')):
            said(self.make(self.row('lane1', 'orc-lane1', made=False)), 'No space?[2J?left')

    def test_only_the_owner_makes_a_launcher(self):
        rows = self.row('lane1', 'orc-lane1', made=False)
        for ids in ((0, 0), (OWNER, 0), (LANE1, OWNER), (OWNER, LANE1)):
            self.refused(self.make(rows, ids=ids), 'no launcher was made')
        self.assertEqual([], os.listdir(self.launch))


class UnfitFileTests(findings.Host):
    def test_a_file_that_somebody_else_could_change_makes_its_launcher_not_generated(self):
        """A-LIBN-S34-03, the side of the check. That ``start`` agrees is in ``RefusalTests``."""
        for name, key in (('run-lane1.sh', 'run'), ('prompts/lane1.role.txt', 'role')):
            path = self.scripts + '/' + name
            for mode, owner, state in ((0o644, OWNER, 'ok'), (0o755, 0, 'ok'), (0o664, OWNER, 'not-generated'),
                                       (0o646, OWNER, 'not-generated'), (0o644, LANE1, 'not-generated')):
                with self.subTest(key=key, mode=oct(mode), owner=owner):
                    rows = self.row('lane1', 'orc-lane1')
                    os.chmod(path, mode)
                    self.owners = {path: owner}
                    found = self.check(rows)
                    self.assertEqual(state, self.one(found, 'MISSING').evidence['launcher'])
                    self.assertEqual([] if state == 'ok' else [{'state': state}],
                                     [one.evidence for one in found if one.word == 'NO-LAUNCHER'])
            self.owners = {}


class RefusalTests(Launch):
    """Each refusal of ``start``, in the plan's order."""

    def test_a_bypass_launcher_refuses_anyone_but_the_owner(self):
        """L3. With a terminal and the right name typed, so that only the owner check is left to say no."""
        for bypass in ('yes', 'no'):
            rows = self.row('lane1', 'orc-lane1', bypass=bypass)
            for ids, said in (((OWNER, 0), 'real and the effective'), ((LANE1, OWNER), 'real and the effective')):
                with self.subTest(bypass=bypass, ids=ids):
                    self.refused(self.at_a_terminal(rows, b'orc-lane1\n', ids=ids), said)
            with self.subTest(bypass=bypass, who='somebody else, whose home has no register'):
                self.refused(self.at_a_terminal(rows, b'orc-lane1\n', ids=(LANE2, LANE2)))
            with self.subTest(bypass=bypass, who='somebody else, in the home of the owner'):
                self.accounts.entries['person'] = (PERSON, self.home)
                self.owners = {path: 0 for path in (self.base, self.base + '/home', self.home)}
                self.refused(self.at_a_terminal(rows, b'orc-lane1\n', ids=(PERSON, PERSON)), 'only the owner')
            with self.subTest(bypass=bypass, who='root, with a register of its own'):
                self.accounts.entries['root'] = (0, self.home)
                self.owners[self.register] = 0
                self.refused(self.at_a_terminal(rows, b'orc-lane1\n', ids=(0, 0)), 'root does not own')
            self.owners = {}
        self.assertEqual([], self.kept('lane-tmux-calls'))
        self.assertEqual(0, self.at_a_terminal(self.row('lane1', 'orc-lane1', bypass='yes'), b'orc-lane1\n'), self.err)

    def test_start_reads_only_the_register_in_the_owners_home(self):
        good = self.row('lane1', 'orc-lane1')
        other = self.file('other/lane-register.txt', good)
        self.refused(self.start('', 'lane1', 'orc-lane1', '--register', other), '--register')
        with mock.patch.dict(os.environ, HOME=os.path.dirname(other)):
            self.refused(self.start(''), 'no row')
            self.assertEqual(0, self.start(good), self.err)

    def test_a_bypass_launcher_without_a_terminal_starts_nothing(self):
        rows = self.row('lane1', 'orc-lane1', bypass='yes')
        self.refused(self.start(rows), 'from a terminal')
        for lacking in ('keyboard', 'screen'):                 # the name is typed, but one of the two is no terminal
            with self.subTest(lacking=lacking):
                self.refused(self.at_a_terminal(rows, b'orc-lane1\n', **{lacking: io.StringIO('orc-lane1\n')}), 'from a terminal')
        self.assertEqual([], self.kept('lane-tmux-calls'))

    def test_a_bypass_lane_starts_only_when_its_name_is_typed(self):
        rows = self.row('lane1', 'orc-lane1', bypass='yes')
        for typed in (b'\n', b'y\n', b'yes\n', b'orc-lane\n', b'orc-lane11\n', b'ORC-LANE1\n', b'orc-lane1 \n', b'\x04', b'\xff\xfe\n'):
            with self.subTest(typed=typed):
                self.refused(self.at_a_terminal(rows, typed), 'was not typed')
        self.assertIn('Type its session name', self.shown)
        with mock.patch.object(lane_launcher, '_confirmed', side_effect=lane_launcher._confirmed) as asked:
            self.assertEqual(0, self.at_a_terminal(rows, b'orc-lane1\n'), self.err)
        self.assertEqual((1, ['orc-lane1'], 'started lane1 orc-lane1\n'), (asked.call_count, self.started(), self.out))

    def test_a_ctrl_c_at_the_question_starts_nothing(self):
        class Keyboard(io.StringIO):
            isatty = staticmethod(lambda: True)

            def readline(self, *_):
                raise KeyboardInterrupt
        self.refused(self.at_a_terminal(self.row('lane1', 'orc-lane1', bypass='yes'), b'', keyboard=Keyboard()), 'was not typed')

    def test_a_lane_without_bypass_needs_no_terminal(self):
        self.assertEqual(0, self.start(self.row('lane1', 'orc-lane1')), self.err)
        self.assertEqual(['orc-lane1'], self.started())

    def script_says(self, said, bypass='no'):
        rows = self.row('lane1', 'orc-lane1', bypass=bypass)
        self.file('scripts/run-lane1.sh', '#!/bin/sh\n# a lane\nexec codex %s "$(cat "$1")"\n' % said)
        return rows

    def test_a_bypass_flag_in_the_run_script_contradicts_the_row(self):
        rows = self.script_says('--dangerously-bypass-approvals-and-sandbox')
        self.refused(self.start(rows), 'bypass=no', 'dangerously')
        self.refused(self.at_a_terminal(rows, b'orc-lane1\n'), 'bypass=no')
        self.assertEqual(0, self.at_a_terminal(self.script_says('--dangerously-x', 'yes'), b'orc-lane1\n'), self.err)

    def test_each_bypass_word_in_the_run_script_contradicts_the_row(self):
        for word in ('--dangerously-skip-permissions', '--DANGEROUSLY-x', '--sandbox danger-full-access', '-c Bypass=1', '--yolo',
                     '--full-auto', '--Full-Auto', '--approval-mode never', '--approval-mode=default'):
            with self.subTest(word=word):
                self.refused(self.start(self.script_says(word)), 'bypass=no')
        rows = self.script_says('--sandbox read-only')
        self.file('scripts/prompts/lane1.role.txt', 'Never bypass a review.\n')                # a role may use the word
        self.assertEqual(0, self.start(rows), self.err)

    def launcher(self, rows):
        """What the check says of the launcher of the one row."""
        return self.one(self.check(rows), 'MISSING').evidence['launcher']

    def test_the_check_and_start_agree_on_a_file_that_somebody_else_could_change(self):
        """A-LIBN-S34-03. The folders above are clean; only the file itself is at fault."""
        for name, key in (('run-lane1.sh', 'run'), ('prompts/lane1.role.txt', 'role')):
            path = self.scripts + '/' + name
            for mode, owner in ((0o664, OWNER), (0o646, OWNER), (0o620, 0), (0o644, LANE1), (0o644, PERSON)):
                with self.subTest(key=key, mode=oct(mode), owner=owner):
                    rows = self.row('lane1', 'orc-lane1')
                    os.chmod(path, mode)
                    self.owners = {path: owner}
                    self.assertEqual('not-generated', self.launcher(rows))
                    self.assertEqual({key: 'unsafe-file'}, self.load(rows).rows[0].unfit)
                    self.refused(self.start(rows), path, 'unsafe-file')
                    self.refused(self.make(rows), key, 'unsafe-file')
            for mode, owner in ((0o644, OWNER), (0o755, 0), (0o600, OWNER)):
                with self.subTest(key=key, mode=oct(mode), owner=owner):
                    rows = self.row('lane1', 'orc-lane1')
                    os.chmod(path, mode)
                    self.owners = {path: owner}
                    self.assertEqual('ok', self.launcher(rows))
                    self.assertEqual({}, self.load(rows).rows[0].unfit)
                    self.assertEqual(0, self.make(rows), self.err)
                    self.assertEqual(0, self.start(rows), self.err)
                    os.unlink(self.up + '/orc-lane1')
                    Path(self.fakes, 'lane-tmux-calls').unlink()
            self.owners = {}

    def test_the_check_and_start_agree_on_a_file_that_is_no_plain_file(self):
        path = self.scripts + '/run-lane1.sh'
        rows = self.row('lane1', 'orc-lane1')
        for make, reason in ((lambda: os.symlink('/bin/true', path), 'symlink'), (lambda: os.mkfifo(path), 'not-regular')):
            os.unlink(path)
            make()
            self.assertEqual('not-generated', self.launcher(rows))
            self.refused(self.start(rows), path, reason)
            self.refused(self.make(rows), reason)

    def test_a_script_below_a_folder_that_others_can_write_is_not_started(self):
        rows = self.row('lane1', 'orc-lane1')
        os.chmod(self.scripts + '/prompts', 0o775)
        self.refused(self.start(rows), 'unsafe-folder', 'role')

    def test_a_launcher_refuses_a_role_file_that_names_a_brief(self):
        """L6. A role, never a task: neither file may name one. The file and the line are said, not the text."""
        for name in ('prompts/lane1.role.txt', 'run-lane1.sh'):
            rows = self.row('lane1', 'orc-lane1')
            path = self.file('scripts/' + name, 'You are a lane.\nsecret words\nRead TASK-review-588.md now.\n')
            with self.subTest(name=name):
                self.refused(self.start(rows), path, 'line 3')
                self.assertNotIn('secret', self.err)
        self.assertEqual([], self.kept('lane-tmux-calls'))

    def test_a_lane_that_runs_already_is_not_started_again(self):
        Path(self.up, 'orc-lane1').touch()
        self.refused(self.start(self.row('lane1', 'orc-lane1')), 'running already')

    def test_only_a_clear_no_of_tmux_lets_a_lane_start(self):
        rows = self.row('lane1', 'orc-lane1')
        for said in ("echo 'sudo: a password is required' >&2; exit 1", 'exit 1', 'exit 2', 'exit 137', 'exit 124',
                     "echo x; echo \"can't find session: orc-lane1\" >&2; exit 1", "echo \"can't find session: a\" >&2; echo more >&2; exit 1",
                     "echo 'error connecting to /tmp/x (Permission denied)' >&2; exit 1"):
            with self.subTest(said=said):
                Path(self.fakes, 'say-has-session').write_text(said + '\n', encoding='utf-8')
                self.refused(self.start(rows), 'did not say')
        for reason in ('call-timeout', 'bad-output', 'route-failed'):
            self.refused(self.start(rows, call=lambda words, env: lane_io.Answer(reason)), 'did not say', reason)
        self.refused(self.start(rows, sudo=self.fakes + '/no-such-sudo'), 'did not say')

    def test_no_server_is_a_clear_no(self):
        for said in ('no server running on /tmp/tmux-1/default', 'error connecting to /tmp/tmux-1/default (No such file or directory)'):
            answers = [lane_io.Answer(None, 1, b'', said.encode('ascii') + b'\n'), lane_io.Answer(None, 0), lane_io.Answer(None, 0)]
            self.assertEqual(0, self.start(self.row('lane1', 'orc-lane1'), call=lambda words, env: answers.pop(0)), self.err)
            self.assertEqual([], answers)


class StartTests(Launch):
    def words(self, user='lane1', **options):
        """The words of every call, with the real paths. Nothing is run."""
        calls = []

        def call(words, env):
            calls.append(words)
            return lane_io.Answer(None, 1, b'', b"can't find session: x\n") if len(calls) == 1 else lane_io.Answer(None, 0)

        self.assertEqual(0, self.start(self.row(user, 'orc-x'), user, 'orc-x', call=call, sudo='/usr/bin/sudo', tmux='/usr/bin/tmux',
                                       **options), self.err)
        return calls

    def test_the_words_of_the_start_are_exactly_these(self):
        ask = ['has-session', '-t', '=orc-x']
        for user, route, home in (('lane1', ['/usr/bin/sudo', '-n', '-H', '-u', 'lane1', '--', '/usr/bin/tmux'], '/home/lane1'),
                                  ('owner', ['/usr/bin/tmux'], self.home)):
            begin = ['new-session', '-d', '-s', 'orc-x', '-c', home, '--', '%s/run-%s.sh' % (self.scripts, user),
                     '%s/prompts/%s.role.txt' % (self.scripts, user)]
            with self.subTest(user=user):
                self.assertEqual([route + ask, route + begin, route + ask], self.words(user))

    def test_the_programs_defaults_are_the_real_ones(self):
        names = inspect.signature(lane_launcher.start_lane).parameters
        self.assertEqual(('/', '/etc/login.defs', '/usr/bin/sudo', '/usr/bin/tmux', lane_io.call, lane_io.owner_of),
                         tuple(names[name].default for name in ('start', 'login_defs', 'sudo', 'tmux', 'call', 'owner_of')))
        names = inspect.signature(lane_launcher.make).parameters
        self.assertEqual(('/', '/etc/login.defs', lane_io.owner_of), tuple(names[name].default for name in ('start', 'login_defs', 'owner_of')))
        tree = ast.parse(PROGRAM.read_text(encoding='utf-8'))
        calls = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func) == 'main']
        self.assertEqual(['main()'], calls)

    def test_start_does_not_pass_on_the_tmux_variables(self):
        with mock.patch.dict(os.environ, TMUX='/tmp/other,1,0', TMUX_TMPDIR='/tmp/other', LANE_MARK='stays'):
            for user in ('lane1', 'owner'):
                self.assertEqual(0, self.start(self.row(user, 'orc-' + user), user, 'orc-' + user), self.err)
        for command, times in (('has-session', 4), ('new-session', 2)):
            got = self.kept('env-' + command)
            self.assertEqual([], [line for line in got if line.startswith(('TMUX=', 'TMUX_TMPDIR='))], command)
            self.assertEqual(times, got.count('LANE_MARK=stays'), command)
        self.assertEqual(3, len(self.kept('lane-sudo-calls')))                                # none for the owner's own lane

    def test_a_start_without_an_answer_is_not_tried_again_and_not_called_a_start(self):
        for reason in ('call-timeout', 'bad-output'):
            calls = []

            def call(words, env):
                calls.append(words)
                return lane_io.Answer(None, 1, b'', b"can't find session: x\n") if len(calls) == 1 else lane_io.Answer(reason)

            self.assertEqual(1, self.start(self.row('lane1', 'orc-lane1'), call=call))
            self.assertEqual(('', 2), (self.out, len(calls)))
            self.assertIn('not known whether orc-lane1 was started (%s): run the lane check' % reason, self.err)

    def test_a_start_that_tmux_refuses_is_said_with_its_words_cleaned(self):
        Path(self.fakes, 'say-new-session').write_text("printf 'duplicate session: \\033[2Jx\\nmore\\n' >&2; exit 1\n", encoding='utf-8')
        self.assertEqual(2, self.start(self.row('lane1', 'orc-lane1')))
        self.assertIn('duplicate session: ?[2Jx', self.err)
        self.assertEqual(('', 1), (self.out, len(self.err.splitlines())))

    def test_started_is_said_only_after_tmux_was_asked_again(self):
        rows = self.row('lane1', 'orc-lane1')
        Path(self.fakes, 'say-new-session').write_text('exit 0\n', encoding='utf-8')           # its run script ended at once
        self.assertEqual((1, ''), (self.start(rows), self.out))
        self.assertIn('is gone again', self.err)
        self.assertEqual(['has-session', 'new-session', 'has-session'], [line.split()[0] for line in self.kept('lane-tmux-calls')])
        answers = [lane_io.Answer(None, 1, b'', b"can't find session: x\n"), lane_io.Answer(None, 0), lane_io.Answer('call-timeout')]
        self.assertEqual((1, ''), (self.start(rows, call=lambda words, env: answers.pop(0)), self.out))
        self.assertIn('not known', self.err)

    def test_the_launcher_step_of_12_22(self):
        """The day replayed, with a launcher: the check names the lane, and the owner brings it back by hand."""
        rows = self.row('lane2', 'orc-codexpc', bypass='yes', made=False)
        found = self.check(rows)
        self.assertEqual([('MISSING', 'lane2', 'orc-codexpc'), ('NO-LAUNCHER', 'lane2', 'orc-codexpc')], self.told(found))
        self.assertEqual(0, self.make(rows, 'lane2', 'orc-codexpc'), self.err)
        found = self.check(rows)
        self.assertEqual([('MISSING', 'lane2', 'orc-codexpc')], self.told(found))
        self.assertEqual({'bypass': 'yes', 'launcher': 'ok', 'other_server': False}, found[0].evidence)
        self.refused(self.start(rows, 'lane2', 'orc-codexpc'), 'from a terminal')              # a timer, or an agent's shell
        self.assertEqual(0, self.at_a_terminal(rows, b'orc-codexpc\n', 'lane2', 'orc-codexpc'), self.err)
        self.assertEqual(['orc-codexpc'], self.started())
        self.running('lane2', 'orc-codexpc')
        self.assertEqual([], self.told(self.check(rows)))


class CommandTests(Launch):
    def test_a_launcher_takes_no_arguments_and_runs_exactly_one_program(self):
        """The generated file itself, with a stand-in where the program is installed."""
        ran = self.fakes + '/ran'
        self.file('home/owner/.orchestra/lanes/lane_launcher.py', 'import sys\nopen(%r, "a").write(repr(sys.argv[1:]) + "\\n")\n' % ran)
        self.assertEqual(0, self.make(self.row('lane1', 'orc-lane1', made=False)), self.err)
        for more in (['TASK-1.md'], [''], ['--user', 'lane2']):
            done = subprocess.run([self.launch + '/orc-lane1.sh'] + more, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual((2, b'', b'this launcher takes no arguments\n'), (done.returncode, done.stdout, done.stderr))
        self.assertFalse(os.path.exists(ran))
        done = subprocess.run([self.launch + '/orc-lane1.sh'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual((0, b''), (done.returncode, done.stderr))
        self.assertEqual([repr(['start', '--script-root', self.scripts, '--user', 'lane1', '--session', 'orc-lane1'])],
                         Path(ran).read_text(encoding='utf-8').splitlines())

    def test_start_has_no_option_for_a_task(self):
        rows = self.row('lane1', 'orc-lane1')
        for more in (['TASK-1.md'], ['--task', 'x'], ['--brief', 'x'], ['--role', 'x'], ['--prompt', 'x'], ['--', 'x'], ['--sess', 'x']):
            with self.subTest(more=more):
                self.refused(self.start(rows, 'lane1', 'orc-lane1', *more), 'Nothing was made or started.')
        self.assertEqual([], self.kept('lane-tmux-calls'))

    def run_it(self, program, *arguments):
        done = subprocess.run([sys.executable, '-I', str(program)] + list(arguments), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertNotIn(b'Traceback', done.stderr)
        return done.returncode, done.stdout, done.stderr.decode('utf-8')

    def test_a_command_line_it_does_not_know_is_exit_2(self):
        lane = ['--user', 'lane1', '--session', 'orc-libn-none']
        for arguments in [[], ['stop'], ['start'], ['make'], ['start', '--user', 'lane1'], ['start'] + lane + ['--register', '/x']] + [
                [command] + lane + ['--script-root', root] for command in ('make', 'start') for root in ('', '/', '//', 'rel/dir', '/a/../b')]:
            with self.subTest(arguments=arguments):
                code, out, err = self.run_it(PROGRAM, *arguments)
                self.assertEqual((2, b''), (code, out))
                self.assertIn('Nothing was made or started.', err)

    def test_the_real_command_line_refuses_a_lane_no_register_names(self):
        """The one run through the real defaults, from a copy and isolated. It ends at the register, before sudo or tmux."""
        folder = self.scratch()
        for name in ('lane_launcher.py', 'lane_check.py', 'lane_register.py', 'lane_io.py'):
            shutil.copy(str(private.FOLDER / name), folder)
        for command in ('make', 'start'):
            code, out, err = self.run_it(folder + '/lane_launcher.py', command, '--user', 'nobodyhere', '--session', 'orc-libn-none')
            self.assertEqual((2, b'', 1), (code, out, len(err.splitlines())), err)
            self.assertTrue(err.startswith('lane_launcher.py: nobodyhere orc-libn-none: '), err)

    def test_a_copy_without_its_libraries_says_so(self):
        names = ['lane_launcher.py', 'lane_check.py', 'lane_register.py', 'lane_io.py']
        for lacking in names[1:]:
            folder = self.scratch()
            for name in names:
                if name != lacking:
                    shutil.copy(str(private.FOLDER / name), folder)
            code, out, err = self.run_it(folder + '/lane_launcher.py', 'start', '--user', 'lane1', '--session', 'orc-x')
            self.assertEqual((2, b''), (code, out))
            self.assertIn(lacking + ' is not beside this program', err)


@unittest.skipUnless(private.HAVE_TMUX, 'tmux is not installed')
class PrivateServerTests(Launch):
    """Real starts, on a private server only, with this account as the lane."""

    def setUp(self):
        super().setUp()
        self.tmux = private.PrivateTmux(self.fakes)
        self.addCleanup(self.tmux.stop)
        self.assertNotEqual(OWNER, os.getuid())
        self.lane_home = self.folder('home/lane1')
        self.accounts.entries['lane1'] = (os.getuid(), self.lane_home)
        self.real = dict(tmux=self.tmux.path, login_defs=self.file('etc/one.defs', 'UID_MIN 1\n'))

    def lane(self, session):
        """A row whose run script writes down what it was given, and stays."""
        rows = self.row('lane1', session)
        self.file('scripts/run-lane1.sh', '#!/bin/sh\n{ pwd; echo "$#"; echo "$1"; } > got.new\nmv got.new got\nexec sleep 60\n', 0o755)
        return rows

    def names(self):
        return sorted(self.tmux.run('list-sessions', '-F', '#{session_name}')[1].decode('ascii').split())

    def got(self):
        path = Path(self.lane_home, 'got')
        for _ in range(200):
            if path.exists():
                break
            private_wait()
        self.assertTrue(path.exists(), 'the run script did not run')
        return path.read_text(encoding='utf-8').splitlines()

    def test_a_lane_is_started_with_its_role_file_as_the_one_argument(self):
        rows = self.lane('orc-lane1')
        with mock.patch.dict(os.environ, TMUX='/tmp/other,1,0', TMUX_TMPDIR=self.scratch()):
            self.assertEqual(0, self.start(rows, **self.real), self.err)
        self.assertEqual((['orc-lane1'], 'started lane1 orc-lane1\n'), (self.names(), self.out))
        self.assertEqual([self.lane_home, '1', self.scripts + '/prompts/lane1.role.txt'], self.got())
        self.assertEqual(2, self.start(rows, **self.real))
        self.assertIn('running already', self.err)
        self.assertEqual(['orc-lane1'], self.names())

    def test_a_launcher_is_not_stopped_by_a_longer_name(self):
        """orc-codexpc runs and orc-codex is to be started. Without ``=`` tmux would answer for the longer name."""
        code, _, err = self.tmux.run('new-session', '-d', '-s', 'orc-codexpc', '--', '/bin/sleep', '60')
        self.assertEqual(0, code, err)
        self.assertEqual(0, self.start(self.lane('orc-codex'), 'lane1', 'orc-codex', **self.real), self.err)
        self.assertEqual(['orc-codex', 'orc-codexpc'], self.names())

    def test_a_run_script_that_cannot_run_is_not_called_started(self):
        rows = self.lane('orc-lane1')
        os.chmod(self.scripts + '/run-lane1.sh', 0o644)
        self.tmux.run('new-session', '-d', '-s', 'other', '--', '/bin/sleep', '60')
        real = lane_io.call

        def call(words, env):
            if 'has-session' in words and len(calls) == 2:     # tmux sees the end of the script a moment later
                for _ in range(200):
                    if 'orc-lane1' not in self.names():
                        break
                    private_wait()
            calls.append(words)
            return real(words, env=env)

        calls = []
        self.assertEqual((1, ''), (self.start(rows, call=call, **self.real), self.out))
        self.assertIn('is gone again', self.err)


def private_wait():
    import time
    time.sleep(0.05)


@unittest.skipUnless(private.HAVE_TMUX, 'tmux is not installed')
class WholeModuleTests(unittest.TestCase):
    def test_no_tmux_call_of_the_module_goes_out_without_a_private_server(self):
        self.assertIsNotNone(lane_launcher, NO_LAUNCHER)
        folder = tempfile.mkdtemp(prefix='libn-')
        self.addCleanup(shutil.rmtree, folder, True)
        report = private.run_module_guarded(__file__, folder)
        self.assertGreater(report['ran'], 30, report['said'])
        self.assertEqual([], report['stopped'])
        self.assertEqual([], report['bad'], report['said'])
        self.assertGreater(len(report['wrapped']), 0)
        for line in report['wrapped']:
            self.assertRegex(line, r'\Aexec /usr/bin/tmux -f /dev/null -L [a-z]+ "\$@"\Z')


class SourceTests(unittest.TestCase):
    """What must hold everywhere, Windows included."""

    def setUp(self):
        self.assertIsNotNone(lane_launcher, NO_LAUNCHER)

    def test_no_module_level_import_is_posix_only(self):
        found = set()
        for node in ast.parse(PROGRAM.read_text(encoding='utf-8')).body:
            for part in ast.walk(node) if isinstance(node, (ast.Try, ast.If)) else [node]:
                if isinstance(part, ast.Import):
                    found |= {alias.name.split('.')[0] for alias in part.names}
                elif isinstance(part, ast.ImportFrom):
                    found.add(part.module.split('.')[0])
        self.assertIn('lane_io', found)
        self.assertEqual(set(), found & POSIX_ONLY)

    def test_the_program_imports_where_the_posix_modules_are_missing(self):
        code = ('import sys\nfor name in %r:\n    sys.modules[name] = None\nsys.path.insert(0, sys.argv[1])\n'
                'import lane_launcher\nprint("imported")\n' % sorted(POSIX_ONLY - {'posix'}))
        done = subprocess.run([sys.executable, '-c', code, str(private.FOLDER)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(b'imported', done.stdout.strip(), done.stderr)

    def test_the_program_compiles_without_a_deprecation_warning(self):
        folder = tempfile.mkdtemp(prefix='libn-')
        self.addCleanup(shutil.rmtree, folder, True)
        with warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            py_compile.compile(str(PROGRAM), cfile=os.path.join(folder, 'x.pyc'), doraise=True)

    def test_an_old_interpreter_is_told_so_before_anything_else(self):
        code = ('import collections, runpy, sys\n'
                'sys.version_info = collections.namedtuple("v", "major minor micro releaselevel serial")(3, 6, 8, "final", 0)\n'
                'runpy.run_path(sys.argv[1], run_name="__main__")\n')
        done = subprocess.run([sys.executable, '-c', code, str(PROGRAM)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        said = done.stderr.decode('utf-8')
        self.assertEqual((2, b'', 1), (done.returncode, done.stdout, len(said.strip().splitlines())), said)
        self.assertTrue(said.startswith('lane_launcher.py needs Python 3.10 or newer and was started with Python 3.6.8 ('), said)

    def test_nothing_else_in_the_folder_names_the_program_to_run_it(self):
        """No program of the kit starts a lane: the others know the launcher only as a path to print or compare."""
        for path in sorted(private.FOLDER.glob('*.py')):
            if path != PROGRAM:
                tree = ast.parse(path.read_text(encoding='utf-8'))
                imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
                self.assertNotIn('lane_launcher', imported, path.name)
                self.assertNotIn('new-session', path.read_text(encoding='utf-8'), path.name)


class ChangedNameTests(unittest.TestCase):
    def test_a_changed_name_is_told_by_its_bytes(self):
        """A-LIBN-S34-04. No file system encoding decides whether a name was changed."""
        self.assertIsNotNone(lane_check, NO_CHECK)
        looks = {'lane1': lane_check.Look(None, [lane_check.Session(b'plain', 5), lane_check.Session(b'odd\x01', 5)])}
        with mock.patch.object(lane_check.os, 'fsdecode', lambda name: name.decode('cp037')):
            found = [one for one in lane_check._of_sessions([], looks) if one.word == 'EXTRA']
        self.assertEqual({b'plain': False, b'odd\x01': True}, {one.name: 'subkey' in one.evidence for one in found})


if __name__ == '__main__':
    if private.CHILD_FLAG in sys.argv:
        private.child_main(sys.modules['__main__'], WHOLE)
    else:
        unittest.main()
