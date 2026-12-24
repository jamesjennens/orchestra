#!/usr/bin/env python3
"""The read-only check of the lanes of this host (tools/lanecheck; kittrial-libn).

This part looks: it asks each lane user's tmux server for its panes, with one fixed command, and reads the
process list. It never starts, types into, attaches to or kills a session, and it reads no screen. The one
tmux command here is ``look_words``; ``-N`` forbids tmux to start a server for it.

An answer is a fact only if tmux gave it. A call that failed, was cut off or never came back is a reason
why the user could not be checked, and never "no sessions". What a server says is not trusted: names are
cleaned before they are shown, and a pane counts only if its process belongs to the lane user.

The findings, the printed list and the command line come with a later slice: until then the program refuses.
Nothing here imports a POSIX-only module at module level.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('lane_check.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import hashlib
import os
import re
import time

# ``python3 -I`` leaves the program's own folder out. It is added last, so nothing in it can stand in for
# a module of the standard library.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.append(_HERE)
import lane_io  # noqa: E402

SUDO, TIMEOUT, TMUX = '/usr/bin/sudo', '/usr/bin/timeout', '/usr/bin/tmux'
PANES = '#{session_created} #{pane_pid} #{pane_dead} #{session_name}'
#: No call starts later than this into a pass. The last one ends within its own deadline, so within 60 s.
LAST_START = 50.0
#: A process with the words of our call that is older than a call can be: the parent's deadline.
LEFT_OVER = lane_io.DEADLINE
COMMAND_LINE = 4 * 1024
NAME_LENGTH = 64

LINE = re.compile(rb'([0-9]{1,20}) ([0-9]{1,10}) ([01]) (.+)', re.DOTALL)
NO_SERVER = re.compile(rb'(?:no server running on [^\n]+|error connecting to [^\n]+ \(No such file or directory\))\n?')
#: ``timeout -s KILL`` ends itself with the same signal: a shell or sudo says 137, a direct parent sees -9.
#: One that outlives its command says 124, "timed out". tmux itself ends with 0 or 1.
KILLED = (137, -9, 124)

INTERPRETER = re.compile(r'(node|bun|python)(?:[0-9]+(?:\.[0-9]+)*)?')
ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=.*', re.DOTALL)
#: Options of ``env`` whose value is the next word.
ENV_VALUE = ('-u', '--unset', '-C', '--chdir')
#: What runs in a lane when no agent does.
NOT_AN_AGENT = {'sh', 'bash', 'dash', 'ash', 'zsh', 'ksh', 'mksh', 'fish', 'csh', 'tcsh', 'sleep', 'timeout'}


# ------------------------------------------------------------------------------------ the process list

class Process:
    """One process: ``owner`` is st_uid of /proc/PID, ``started`` seconds after boot, ``words`` its command line."""

    def __init__(self, pid, owner, parent, state, started, comm, words):
        self.pid, self.owner, self.parent, self.state = pid, owner, parent, state
        self.started, self.comm, self.words = started, comm, words

    @property
    def zombie(self):
        return self.state in ('Z', 'X')


class Processes:
    """/proc, read with no privilege. ``proc``, ``owner_of`` and ``ticks`` are handed in by the tests."""

    def __init__(self, proc='/proc', owner_of=lane_io.owner_of, ticks=None):
        self.proc, self.owner_of = proc, owner_of
        self.ticks = ticks or os.sysconf('SC_CLK_TCK')

    def _read(self, *parts):
        with open(os.path.join(self.proc, *parts), 'rb') as handle:
            return handle.read(COMMAND_LINE)

    def hidden(self):
        """Are other users' processes hidden (mount option hidepid)? Asked of process 1.

        Its owner, its command line AND its status must be readable, because ``left_over`` needs all three
        of a process of root. If one is not, a leftover ``sudo`` could not be seen."""
        try:
            self.owner_of(os.path.join(self.proc, '1'), os.stat(os.path.join(self.proc, '1')))
            return not self._read('1', 'cmdline') or self.real_uid(1) is None
        except OSError:
            return True

    def uptime(self):
        """Seconds since boot, so that no wall clock is read."""
        return float(self._read('uptime').split()[0])

    def real_uid(self, pid):
        """The first number of ``Uid:`` in /proc/PID/status, or None."""
        try:
            match = re.search(rb'^Uid:\s+([0-9]+)', self._read(str(pid), 'status'), re.MULTILINE)
        except OSError:
            return None
        return int(match.group(1)) if match else None

    def one(self, pid):
        """The ``Process``, or None if it has gone or cannot be read."""
        folder = os.path.join(self.proc, str(pid))
        try:
            owner = self.owner_of(folder, os.stat(folder))
            text, line = self._read(str(pid), 'stat'), self._read(str(pid), 'cmdline')
            # comm may hold spaces and brackets ("tmux: server"), so the split is after the LAST bracket.
            begins, ends = text.index(b'('), text.rindex(b')')
            rest = text[ends + 1:].split()
            words = tuple(line[:-1].split(b'\0') if line.endswith(b'\0') else line.split(b'\0')) if line else ()
            return Process(pid, owner, int(rest[1]), rest[0].decode('ascii', 'replace'), int(rest[19]) / self.ticks,
                           os.fsdecode(text[begins + 1:ends]), tuple(os.fsdecode(word) for word in words))
        except (OSError, ValueError, IndexError):
            return None

    def all(self):
        """pid -> ``Process``, for every process there is."""
        found = {}
        for name in os.listdir(self.proc):
            if name.isdigit():
                process = self.one(int(name))
                if process is not None:
                    found[process.pid] = process
        return found

    def left_over(self, words, me, older_than=LEFT_OVER):
        """Is an earlier call with exactly these words still there?

        Anybody can start a process with the same words, and with them hide a lane from this check. So it
        counts only if /proc/PID belongs to root or to the checker, AND its real uid is one of the two (a
        setuid-root program started by somebody else has owner 0 and keeps their real uid), and if it is no
        zombie. A younger one belongs to another check that is running now."""
        for process in self.all().values():
            if process.words == tuple(words) and self.uptime() - process.started > older_than and not process.zombie \
                    and process.owner in (0, me) and self.real_uid(process.pid) in (0, me):
                return True
        return False


# ------------------------------------------------------------------------------------------- the call

def look_words(user, own=False, sudo=SUDO, timeout=TIMEOUT, tmux=TMUX):
    """The one command of the check. Only the user name varies; for the checker's own lanes sudo is left out."""
    route = [] if own else [sudo, '-n', '-u', user, '--']
    return route + [timeout, '-s', 'KILL', '8', tmux, '-N', 'list-panes', '-a', '-F', PANES]


class Session:
    """One tmux session. ``name`` is what the server said, as bytes, and is only ever compared; ``shown`` is
    the cleaned name for people and events. ``panes`` holds (pid, dead)."""

    def __init__(self, name, created):
        self.name, self.shown, self.created, self.panes = name, clean(name), created, []


class Look:
    """What is known of one user: ``sessions`` if ``reason`` is None, else why it could not be looked at."""

    def __init__(self, reason=None, sessions=None):
        self.reason, self.sessions = reason, sessions


def clean(name):
    """A name of at most 64 printable characters, without quotes and backslashes.

    A changed name ends with ``~`` and 8 digits of the SHA-256 of the real one, so that two names which look
    the same when cleaned stay two. ``name`` is bytes and is never decoded before it is clean."""
    text = ''.join(chr(byte) if 0x20 <= byte <= 0x7e and byte not in b'"\\' else '?' for byte in name)
    if text.encode('ascii') == name and len(text) <= NAME_LENGTH:
        return text
    return text[:NAME_LENGTH - 9] + '~' + hashlib.sha256(name).hexdigest()[:8]


def read_answer(answer):
    """The ``Look`` a ``lane_io.Answer`` stands for."""
    if answer.reason is not None:
        return Look(answer.reason)
    if answer.code in KILLED:
        return Look('call-timeout')
    if answer.code == 1 and not answer.out and NO_SERVER.fullmatch(answer.err):
        return Look(None, [])
    if answer.code != 0:
        return Look('route-failed')
    if answer.out and not answer.out.endswith(b'\n'):
        return Look('bad-output')
    sessions = {}
    for line in answer.out.split(b'\n')[:-1]:
        match = LINE.fullmatch(line)
        if not match:
            return Look('bad-output')
        created, pid, dead, name = match.groups()
        session = sessions.setdefault(name, Session(name, int(created)))
        session.panes.append((int(pid), dead == b'1'))
    return Look(None, list(sessions.values()))


def look(users, me, processes=None, sudo=SUDO, timeout=TIMEOUT, tmux=TMUX, call=lane_io.call, clock=time.monotonic):
    """(hidden, {user: Look}) for ``users``, a list of (user, uid), asked once each, one after another.

    If /proc hides other users' processes, a leftover ``sudo`` could not be seen and each pass would add
    one. Then no ``sudo`` call is made at all; the checker's own lanes need none and are still looked at."""
    processes = processes or Processes()
    begun = clock()
    hidden, found = processes.hidden(), {}
    for user, uid in users:
        if user in found:
            continue
        own = uid == me
        words = look_words(user, own, sudo, timeout, tmux)
        if hidden and not own:
            found[user] = Look('proc-hidden')
        elif clock() - begun > LAST_START:
            found[user] = Look('pass-deadline')
        elif lane_io.pending(words) or processes.left_over(words, me):
            found[user] = Look('call-outstanding')
        elif clock() - begun > LAST_START:                     # again: the scan took time as well
            found[user] = Look('pass-deadline')
        else:
            found[user] = read_answer(call(words))
    return hidden, found


# ------------------------------------------------------------------------------- is an agent there?

class Verdict:
    """``word``: ``agent``, ``stale``, ``quiet`` (no agent yet, but younger than the gap), ``not-judged``
    (``agent=none``) or ``proc-hidden``. ``youngest`` is None if the session has no process left."""

    def __init__(self, word, panes, youngest=None):
        self.word, self.panes, self.youngest = word, panes, youngest


def judge(session, uid, me, agents, gap, table, now, hidden=False):
    """Does an agent run in this session?

    ``table`` is ``Processes.all()`` read AFTER the session was listed and ``now`` the uptime after that.
    ``agents`` holds the names of the row, or is None if it names none. Only live processes of the lane user
    count, whatever the server said. A pane that is dead, or whose process is gone or somebody else's, has
    none: without an agent in another pane the session is stale at once, with no ``gap``."""
    panes = len(session.panes)
    if agents == ('none',):
        return Verdict('not-judged', panes)
    if hidden and uid != me:
        return Verdict('proc-hidden', panes)
    children = {}
    for process in table.values():
        children.setdefault(process.parent, []).append(process.pid)
    gone, tree, waiting = False, {}, []
    for pid, dead in session.panes:
        if dead or pid not in table or table[pid].owner != uid or table[pid].zombie:
            gone = True
        else:
            waiting.append(pid)
    while waiting:
        pid = waiting.pop()
        if pid not in tree:
            tree[pid] = table[pid]
            waiting.extend(children.get(pid, ()))
    mine = [process for process in tree.values() if process.owner == uid and not process.zombie]
    youngest = max(0, int(min(now - process.started for process in mine))) if mine else None
    if any(is_agent(process, agents) for process in mine):
        return Verdict('agent', panes, youngest)
    if gone or not mine or min(now - process.started for process in mine) > gap:
        return Verdict('stale', panes, youngest)
    return Verdict('quiet', panes, youngest)


def _file(word):
    return word.rpartition('/')[2]


def is_agent(process, agents):
    """Is this process one of ``agents``? Without names: is it anything but a shell, ``sleep`` or ``timeout``?"""
    first = _file(process.words[0]) if process.words else ''
    if agents is None:
        # A script has its own name as comm and its shell as first word, and a login shell begins with "-".
        return process.comm not in NOT_AN_AGENT and first.lstrip('-') not in NOT_AN_AGENT
    # Linux cuts comm to 15 bytes.
    if process.comm in [os.fsdecode(os.fsencode(name)[:15]) for name in agents]:
        return True
    return bool({first, *programs(process.words)} & set(agents))


def programs(words):
    """The file names of what a command line runs behind an interpreter or a wrapper; none if there is none."""
    words, found = list(words), set()
    while words and _file(words[0]) == 'env':
        del words[0]
        while words and (words[0].startswith('-') or ASSIGNMENT.fullmatch(words[0])):
            del words[:2 if words[0] in ENV_VALUE else 1]
        found = {_file(word) for word in words[:1]}            # the rule starts again behind env
    if not words:
        return found
    name, rest = _file(words[0]), words[1:]
    if name in ('uv', 'uvx'):                                  # their options take values: loose on purpose
        return found | {_file(word) for word in rest[:8] if not word.startswith('-')}
    match = INTERPRETER.fullmatch(name)
    for place, word in enumerate(rest if match else ()):
        if match.group(1) == 'python' and word == '-c':        # a text, not a program
            break
        if match.group(1) == 'python' and word == '-m':
            return found | {_file(module) for module in rest[place + 1:place + 2]}
        if not word.startswith('-'):
            return found | {_file(word)}
    return found


if __name__ == '__main__':
    # Exit 0 would read as "everything checked, nothing found".
    sys.stderr.write('lane_check.py cannot report on lanes yet: this copy holds only the part that looks. '
                     'Nothing was checked.\n')
    sys.exit(2)
