#!/usr/bin/env python3
"""Make the launcher of a lane from its register row, and start a lane (tools/lanecheck; kittrial-libn).

``make`` writes one small script from one row and starts nothing. ``start`` is what that script runs. It reads
the row again each time, so a launcher holds no rule that could grow old.

A lane gets a role and never a task: its run script is started with one argument, the path of the role file.
There is no option for a task, and none for another register. A lane that runs with approvals bypassed needs a
terminal and its session name typed by a person. That stops an accident; it cannot tell the owner from an
agent that runs under the owner's account and works a terminal.

Nothing in the kit runs a launcher. Exit 0: done. 2: refused, and nothing was made or started. 1: a start was
tried, and it is not known that the lane runs; or a launcher was written, and a crash of the host may undo it.
Nothing here imports a POSIX-only module at module level.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('lane_launcher.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import errno
import os
import re
import secrets

# ``python3 -I`` leaves the program's own folder out. It is added last, so nothing in it can stand in for
# a module of the standard library.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.append(_HERE)
try:
    import lane_check  # noqa: E402
    import lane_io  # noqa: E402
    import lane_register  # noqa: E402
except ModuleNotFoundError as _missing:                        # a copy that was not copied whole
    sys.stderr.write('lane_launcher.py: %s.py is not beside this program. Nothing was carried out.\n' % _missing.name)
    sys.exit(2)

#: What a run script says when it turns approvals off, in any case. A row with ``bypass=no`` must not name such a script.
BYPASS_WORDS = (b'dangerously', b'danger-full-access', b'bypass', b'yolo', b'--full-auto', b'--approval-mode')
#: With these a call inside a tmux session would look at one server and start the lane on another.
NOT_PASSED_ON = ('TMUX', 'TMUX_TMPDIR')
ABSENT = re.compile(rb"can't find session: [^\n]+\n?")


class Refusal(Exception):
    """Why nothing was made or started, in one sentence."""


class Unknown(Exception):
    """A start was tried, and it is not known that the lane runs; or a launcher was written and may not last."""


# ------------------------------------------------------------------------------------- the commands

def route(user, own=False, sudo=lane_check.SUDO, tmux=lane_check.TMUX):
    """How tmux is called as ``user``. For a lane of the owner's own account sudo is left out."""
    return [tmux] if own else [sudo, '-n', '-H', '-u', user, '--', tmux]


def ask_words(session):
    """``=`` asks for exactly this name. Without it a longer name that begins the same would answer."""
    return ['has-session', '-t', '=' + session]


def start_words(row):
    """What follows ``--`` is run without a shell: the run script, and the role file as its one argument."""
    return ['new-session', '-d', '-s', row.session, '-c', row.home, '--', row.run, row.role]


# ------------------------------------------------------------------------------- what both have to ask

def _owned(ids, start, owner_of, accounts):
    """Step 1. The path of the one register there is: that of the user who runs this."""
    real, effective = ids
    if real != effective:
        raise Refusal('the real and the effective user are not the same')
    if real == 0:
        raise Refusal('root does not own a lane register')
    path = lane_register.register_path(real, accounts)
    if owner_of(path, lane_io.look(path, real, start, owner_of)) != real:
        raise Refusal('only the owner of %s may do this' % lane_check.shown_path(path))
    return path


def _row(path, me, host, user, session, script_roots, accounts, login_defs, start, owner_of):
    """Step 2. (register, row): it is there once, has no problem, is complete and names this host."""
    register = lane_register.load(path, me, host, accounts, script_roots, login_defs, start, owner_of)
    row = next((row for row in register.rows if (row.user, row.session) == (user, session)), None)
    if row is None:
        why = ['line %d is %s' % (problem.line, problem.word) for problem in register.problems
               if (problem.user, problem.session) == (user, session)]
        raise Refusal('the register has no row for it that counts' + (': ' + ', '.join(why) if why else ''))
    faults = register.row_faults(row)
    if faults:
        raise Refusal('its register row cannot be used: ' + ', '.join(faults))
    return register, row


# -------------------------------------------------------------------------------------------- make

def make(user, session, script_roots, host, ids, accounts=None, login_defs=lane_register.LOGIN_DEFS, start='/',
         owner_of=lane_io.owner_of):
    """Write the launcher of one row; its path. A file that ``make`` did not write for this session is left alone."""
    accounts, me = accounts or lane_register.SystemAccounts(), ids[0]
    path = _owned(ids, start, owner_of, accounts)
    register, row = _row(path, me, host, user, session, script_roots, accounts, login_defs, start, owner_of)
    if not register.launchable(row):
        raise Refusal('its register row cannot be used: ' + ', '.join(register.file_faults(row)))
    text = os.fsencode(lane_register.launcher_text(register.home, user, session, script_roots))
    folder, _, name = row.launcher.rpartition('/')
    above = lane_io.open_folder(folder, me, start, owner_of)
    try:
        try:
            there = lane_io.read_file(row.launcher, me, start=start, owner_of=owner_of)
        except lane_io.Refused as error:
            there = None if error.reason == 'no-such-file' else b''
        if there is not None and there.split(b'\n')[:2] != text.split(b'\n')[:2]:
            raise Refusal('%s is there already and was not made from this row, so it is left alone'
                          % lane_check.shown_path(row.launcher))
        _replace(above, name, text)
    finally:
        os.close(above)
    return row.launcher


def _replace(folder, name, data):
    """Write ``name`` in the open folder by a new file and a rename, so that no half of it is ever there.

    The folder is synced too: until then a crash of the host can bring the old file back."""
    new = '.%s.%s.new' % (name, secrets.token_hex(8))
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o700, dir_fd=folder)
    try:
        with os.fdopen(fd, 'wb') as handle:
            os.fchmod(fd, 0o700)                               # whatever the umask is
            handle.write(data)
            handle.flush()
            os.fsync(fd)
        os.rename(new, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(new, dir_fd=folder)
        raise
    if hasattr(os, 'O_DIRECTORY'):
        try:
            os.fsync(folder)
        except OSError as error:
            raise Unknown('%s was written, but its folder could not be synced (%s), so a crash of the host may undo it: '
                          'make it again' % (name, errno.errorcode.get(error.errno, 'io-error'))) from None


# ------------------------------------------------------------------------------------------- start

def _confirmed(session, keyboard, screen):
    """Step 3. Did a person at a terminal type the name of the session?"""
    if not (keyboard.isatty() and screen.isatty()):
        raise Refusal('it runs with approvals bypassed, so a person has to start it from a terminal')
    screen.write('%s runs with approvals bypassed. Type its session name to start it: ' % session)
    screen.flush()
    try:
        typed = keyboard.readline().rstrip('\r\n')
    except (KeyboardInterrupt, ValueError):                    # ValueError: bytes that are no text
        typed = ''
    if typed != session:
        raise Refusal('the session name was not typed')


def _is_there(call, words):
    """True or False, or the reason why tmux did not say. Only what tmux says of an absent session is "no"."""
    answer = call(words)
    if answer.reason is not None:
        return answer.reason
    if answer.code == 0:
        return True
    if answer.code == 1 and not answer.out and (ABSENT.fullmatch(answer.err) or lane_check.NO_SERVER.fullmatch(answer.err)):
        return False
    return 'route-failed'


def start_lane(user, session, script_roots, host, ids, keyboard, screen, accounts=None,
               login_defs=lane_register.LOGIN_DEFS, start='/', owner_of=lane_io.owner_of, sudo=lane_check.SUDO,
               tmux=lane_check.TMUX, call=lane_io.call):
    """Start one lane, or say why not. The order is that of the plan: whose register it is, the row, the
    person, the run script, both files, their text, and whether the lane runs already."""
    accounts, me = accounts or lane_register.SystemAccounts(), ids[0]
    path = _owned(ids, start, owner_of, accounts)
    _, row = _row(path, me, host, user, session, script_roots, accounts, login_defs, start, owner_of)
    if row.bypass != 'no':
        _confirmed(session, keyboard, screen)
    files, refused = {}, []
    for key in ('run', 'role'):                                # read once: every step below judges the same bytes
        try:
            files[key] = lane_io.read_file(getattr(row, key), me, start=start, file_owners=(0, me), owner_of=owner_of)
        except lane_io.Refused as error:
            refused.append('%s cannot be used (%s)' % (lane_check.shown_path(error.path), error.reason))
    if row.bypass == 'no':
        said = [word.decode('ascii') for word in BYPASS_WORDS if word in files.get('run', b'').lower()]
        if said:
            raise Refusal('its row says bypass=no and its run script says %s, so one of them has to be corrected' % said[0])
    if refused:
        raise Refusal(refused[0])
    for key, data in files.items():
        places = lane_register.briefs(data)
        if places:
            raise Refusal('a lane gets a role and never a task, and %s names a task or brief in line %d'
                          % (lane_check.shown_path(getattr(row, key)), places[0][0]))
    environment = {name: value for name, value in os.environ.items() if name not in NOT_PASSED_ON}
    begin = route(user, row.uid == me, sudo, tmux)

    def run(words):
        return call(begin + words, env=environment)

    there = _is_there(run, ask_words(session))
    if there is True:
        raise Refusal('it is running already')
    if there is not False:
        raise Refusal('tmux did not say whether it is running (%s)' % there)
    answer = run(start_words(row))
    if answer.reason == 'route-failed':
        raise Refusal('the command that starts it could not be run')
    if answer.reason is not None:
        raise Unknown('it is not known whether %s was started (%s): run the lane check' % (session, answer.reason))
    if answer.code != 0:
        said = lane_check.clean(answer.err.strip().split(b'\n')[0], 200)
        raise Refusal('tmux or sudo refused with code %d%s' % (answer.code, ' (%s)' % said if said else ''))
    there = _is_there(run, ask_words(session))
    if there is False:
        raise Unknown('%s was started and is gone again: run its run script by hand to see why' % session)
    if there is not True:
        raise Unknown('it is not known whether %s was started (%s): run the lane check' % (session, there))


# --------------------------------------------------------------------------------- the command line

def _said(error):
    """The text of an error with nothing in it that a terminal obeys. A path may come from the account database."""
    if isinstance(error, (lane_io.Refused, lane_register.Unreadable)):
        return str(error).replace(error.path, lane_check.shown_path(error.path))
    return str(error) if isinstance(error, Refusal) else lane_check.clean(os.fsencode(str(error)), 4096)


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '%s: %s. Nothing was made or started.\n' % (self.prog, message))


def main(arguments=None, out=None, ids=None, host=None, keyboard=None, screen=None, **doors):
    """The program; its exit code. All but ``arguments`` is set by the tests only; ``doors`` are options of
    ``make`` and ``start_lane``."""
    parser = Arguments(prog='lane_launcher.py', allow_abbrev=False,
                       description='Make the launcher of a lane from its register row, or start the lane.')
    commands = parser.add_subparsers(dest='command', required=True, metavar='make|start')
    for name, text in (('make', 'write the launcher that the register row names; it starts nothing'),
                       ('start', 'start the lane; this is what a launcher runs')):
        command = commands.add_parser(name, allow_abbrev=False, help=text, description=text)
        command.add_argument('--user', required=True, metavar='USER', help='the account of the lane')
        command.add_argument('--session', required=True, metavar='NAME', help='its tmux session')
        command.add_argument('--script-root', action='append', type=lane_check._folder, metavar='DIR',
                             help='where run scripts and prompts are; may be repeated (default: /usr/local/share/orchestra)')
    given = parser.parse_args(arguments)
    if not sys.platform.startswith('linux'):
        parser.error('lanes are started on Linux only')
    out = out or sys.stdout
    ids = ids or (os.getuid(), os.geteuid())
    host = lane_check.clean(os.fsencode(host or os.uname().nodename.partition('.')[0]))
    common = (given.user, given.session, tuple(given.script_root or lane_register.SCRIPT_ROOTS), host, ids)
    lane = '%s %s' % tuple(lane_check.clean(os.fsencode(word)) for word in (given.user, given.session))
    try:
        if given.command == 'make':
            out.write('made %s\n' % lane_check.shown_path(make(*common, **doors)))
        else:
            start_lane(*common, keyboard or sys.stdin, screen or sys.stdout, **doors)
            out.write('started %s\n' % lane)
        return 0
    except Unknown as error:
        sys.stderr.write('lane_launcher.py: %s.\n' % error)
        return 1
    except (Refusal, lane_io.Refused, lane_register.Unreadable, OSError) as error:
        sys.stderr.write('lane_launcher.py: %s: %s: %s.\n' % (
            lane, 'no launcher was made' if given.command == 'make' else 'not started', _said(error)))
        return 2


if __name__ == '__main__':
    sys.exit(main())
