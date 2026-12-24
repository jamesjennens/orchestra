#!/usr/bin/env python3
"""The read-only check of the lanes of this host (tools/lanecheck; kittrial-libn).

It compares the lane register with what runs. It asks each lane user's tmux server for its panes, with one
fixed command, and reads the process list. It never starts, types into, attaches to or kills a session, runs
no launcher and reads no screen. The one tmux command here is ``look_words``; ``-N`` forbids tmux to start a
server for it.

An answer is a fact only if tmux gave it. A call that failed, was cut off or never came back is a reason
why the user could not be checked, and never "no sessions". What a server says is not trusted: names are
cleaned before they are shown, and a pane counts only if its process belongs to the lane user.

It prints one line per finding, worst first, and a summary. Exit 0: everything checked, nothing found. 1:
findings, or something could not be checked. 2: refused to start.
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
import argparse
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
try:
    import lane_register  # noqa: E402
except ModuleNotFoundError:                                    # a copy that was not copied whole: ``main`` says so
    lane_register = None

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
    """What is known of one user: ``sessions`` if ``reason`` is None, else why it could not be looked at.
    ``table`` and ``now`` are the processes and the uptime right after the answer. They belong to it: another
    user's server may hang for seconds, and a session that ended meanwhile would look like a dead one."""

    def __init__(self, reason=None, sessions=None):
        self.reason, self.sessions = reason, sessions
        self.table, self.now = {}, 0.0


def clean(name, length=NAME_LENGTH):
    """A name of at most ``length`` (64) printable characters, without quotes and backslashes.

    A changed name ends with ``~`` and 8 digits of the SHA-256 of the real one, so that two names which look
    the same when cleaned stay two. ``name`` is bytes and is never decoded before it is clean."""
    text = ''.join(chr(byte) if 0x20 <= byte <= 0x7e and byte not in b'"\\' else '?' for byte in name)
    if text.encode('ascii') == name and len(text) <= length:
        return text
    return text[:length - 9] + '~' + hashlib.sha256(name).hexdigest()[:8]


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
            if found[user].sessions:
                found[user].table, found[user].now = processes.all(), processes.uptime()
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


# ------------------------------------------------------------------------------------- the findings

#: The printed order, worst first.
PRINTED = ('MISSING', 'STALE', 'STALE-PROMPT', 'NO-LAUNCHER', 'EXTRA', 'CANNOT-CHECK')
#: The order of the events. EXTRA is last: a user's own scratch sessions must not use up what registered lanes need.
SENT = ('MISSING', 'STALE', 'STALE-PROMPT', 'NO-LAUNCHER', 'CANNOT-CHECK', 'EXTRA')
#: The most EXTRA events of one user in one pass, the one that stands for the rest included.
EXTRA_EVENTS = 4
SERVER = 'tmux: server'
RUN_SCRIPT = re.compile(r'run-.*\.sh', re.DOTALL)
MATCH_LENGTH = 80


class Finding:
    """One finding. ``where`` and ``text`` are what is printed; the rest is what an event about it needs.

    ``session`` is a cleaned name. Two names can look the same when cleaned, so it is never compared: for that a
    session that only its server names has ``name``, its real name as bytes. ``evidence`` holds the fields of the event besides host and session.
    ``reason`` is that of a CANNOT-CHECK, and ``row_problem`` is (line, word) if it is about a bad row."""

    def __init__(self, word, where, text, user=None, session=None, path=None, evidence=None, reason=None,
                 row_problem=None, name=None):
        self.name = name
        self.word, self.where, self.text, self.user, self.session = word, where, text, user, session
        self.path = None if path is None else shown_path(path)
        self.evidence, self.reason, self.row_problem = evidence or {}, reason, row_problem


class Report:
    """What one pass found, in the printed order, and how much it looked at."""

    def __init__(self, host, rows, users, findings):
        self.host, self.rows, self.users = host, rows, users
        self.findings = sorted(findings, key=lambda one: PRINTED.index(one.word))

    def lines(self):
        for one in self.findings:
            yield line_of(one, self.host)
        count = [one.word for one in self.findings].count
        yield ('checked %d rows and %d users on %s: %d missing, %d extra, %d stale, %d without launcher, %d stale prompts, '
               '%d not checked' % (self.rows, self.users, self.host, count('MISSING'), count('EXTRA'), count('STALE'),
                                   count('NO-LAUNCHER'), count('STALE-PROMPT'), count('CANNOT-CHECK')))


def line_of(finding, host):
    return '%-13s %s: %s' % (finding.word, ' '.join([host] + ([finding.where] if finding.where else [])), finding.text)


def shown_path(path):
    """A path as it may be printed or sent. Only its odd characters are replaced; Linux has none over 4096."""
    return clean(os.fsencode(path), 4096)


def launcher_state(register, row, me, script_roots, start='/', owner_of=lane_io.owner_of):
    """``ok``, or why this lane has no launcher that ``make`` would write for its row today."""
    if row.launcher is None:
        outside = [problem for problem in register.problems
                   if (problem.line, problem.field, problem.word) == (row.line, 'launcher', 'outside-folder')]
        return 'outside-folder' if outside else 'none'
    try:
        data = lane_io.read_file(row.launcher, me, start=start, file_owners=(me,), owner_of=owner_of)
    except lane_io.Refused as error:
        if error.reason in ('no-such-file', 'parent-missing'):
            return 'missing-file'
        return 'not-generated' if error.reason == 'file-too-large' else 'unsafe'
    text = lane_register.launcher_text(register.home, row.user, row.session, script_roots)
    return 'ok' if register.launchable(row) and data == os.fsencode(text) else 'not-generated'


def _of_rows(rows, looks, states, serving, me, hidden):
    """MISSING, STALE and NO-LAUNCHER of the rows. A user who could not be looked at has only the last."""
    for row in rows:
        where, state, look = row.user + ' ' + row.session, states[row.line], looks[row.user]
        if state != 'ok':
            yield Finding('NO-LAUNCHER', where, state, row.user, row.session, row.launcher, {'state': state})
        if look.reason is not None:
            continue
        session = {one.name: one for one in look.sessions}.get(row.session.encode('ascii'))
        if session is None:
            if row.expected:
                other = row.uid in serving
                yield Finding('MISSING', where, 'expected after boot, no such session'
                              + ('; this user has a tmux server running' if other else ''), row.user, row.session,
                              evidence={'bypass': row.bypass_word, 'launcher': state, 'other_server': other})
            continue
        verdict = judge(session, row.uid, me, row.agent, row.gap, look.table, look.now, hidden)
        if verdict.word == 'stale':
            agent = ','.join(row.agent) if row.agent else 'not-named'
            evidence = {'agent': agent, 'panes': verdict.panes}
            text = 'no agent process (%s) in %d pane%s' % (agent, verdict.panes, '' if verdict.panes == 1 else 's')
            if verdict.youngest is not None:
                evidence['youngest_s'] = verdict.youngest
                text += ', the youngest process is %d s old' % verdict.youngest
            yield Finding('STALE', where, text, row.user, row.session, evidence=evidence)


def _of_sessions(rows, looks):
    """EXTRA and NO-LAUNCHER of the sessions that no row names, those of lanes (``orc-``) first."""
    named = {(row.user, row.session.encode('ascii')) for row in rows}
    for user, look in looks.items():
        extra = [one for one in look.sessions or () if (user, one.name) not in named]
        for one in sorted(extra, key=lambda one: (not one.name.startswith(b'orc-'), one.name)):
            where = '%s "%s"' % (user, one.shown)              # quoted, so that no name can look like a finding
            evidence = {'state': 'no-row', 'launcher': 'none'}
            if one.shown != os.fsdecode(one.name):             # another session may really be called that
                evidence['subkey'] = 'extra:' + hashlib.sha256(one.name).hexdigest()[:16]
            yield Finding('EXTRA', where, 'a session with no row', user, one.shown, evidence=evidence, name=one.name)
            yield Finding('NO-LAUNCHER', where, 'none', user, one.shown, evidence={'state': 'none'}, name=one.name)


def _of_servers(serving, rows, accounts):
    """EXTRA for each account that runs a tmux server and has no good row. It is never asked, or called a lane."""
    for uid in sorted(serving - {row.uid for row in rows}):
        entry = accounts.by_uid(uid)
        name = clean(os.fsencode(entry[0])) if entry else 'uid-%d' % uid
        text = '%s has a tmux server and is not in the register; its sessions were not looked at' % name
        yield Finding('EXTRA', None, text, name, evidence={'state': 'user-not-in-register'})


def scan(rows, me, script_roots, start='/', owner_of=lane_io.owner_of):
    """STALE-PROMPT, and CANNOT-CHECK for what could not be read: a prompt or run script that names one brief
    gives it to the agent again at every restart.

    Looked at: launcher, run and role of every row, every ``run-*.sh`` in a script root and every file in its
    ``prompts``. A file counts once, for the first row that names it. Of its text only the matched name leaves."""
    files, refused = {}, {}
    for row in rows:
        for path in (row.launcher, row.run, row.role):
            if path is not None:
                files.setdefault(path, row)
    for root in script_roots:
        for folder, wanted in ((root, RUN_SCRIPT), (root + '/prompts', None)):
            try:
                names = lane_io.list_folder(folder, me, start, owner_of=owner_of)
            except lane_io.Refused as error:
                refused.setdefault((error.path, error.reason), (error, None))
                continue
            for name in names:
                if wanted is None or wanted.fullmatch(name):
                    files.setdefault(folder + '/' + name, None)
    for path, row in files.items():
        try:
            places = lane_register.briefs(lane_io.read_file(path, me, start=start, owner_of=owner_of))
        except lane_io.Refused as error:
            if row is None or path != row.launcher or error.reason not in ('no-such-file', 'parent-missing'):
                # A folder at fault is one finding, however many files are below it. An absent launcher is
                # NO-LAUNCHER already.
                refused.setdefault((error.path, error.reason), (error, row if error.path == path else None))
            continue
        if places:
            line, name = places[0]
            name = clean(name.encode('ascii'), MATCH_LENGTH)
            text = 'line %d names %s' % (line, name) + (' (%d such places)' % len(places) if len(places) > 1 else '')
            yield _about_file('STALE-PROMPT', path, text, row, evidence={'line': line, 'match': name, 'matches': len(places)})
    for error, row in refused.values():
        # The events know no no-such-file: it was there when the register or the folder was read.
        reason, detail = ('io-error', 'ENOENT') if error.reason == 'no-such-file' else (error.reason, error.detail)
        yield _about_file('CANNOT-CHECK', error.path, reason + (' (%s)' % detail if detail else ''), row, reason=reason)


def _about_file(word, path, text, row, **more):
    lane = [row.user, row.session] if row else []
    return Finding(word, ' '.join(lane + [shown_path(path)]), text, *(lane or (None, None)), path=path, **more)


def _not_checked(register, looks, hidden):
    if hidden:                                                 # one for the host, not one for each user
        yield Finding('CANNOT-CHECK', None, 'proc-hidden', reason='proc-hidden')
    for user, look in looks.items():
        if look.reason not in (None, 'proc-hidden'):
            yield Finding('CANNOT-CHECK', user, look.reason, user, reason=look.reason)
    for problem in register.problems:
        about = ' '.join(word for word in (problem.user, problem.session) if word)
        about = ', '.join(word for word in (about, problem.field) if word)
        where = '%s line %d' % (shown_path(register.path.rpartition('/')[2]), problem.line)
        yield Finding('CANNOT-CHECK', where, (problem.reason or problem.word) + (' (%s)' % about if about else ''),
                      problem.user, problem.session, problem.path or register.path, reason=problem.reason or 'register-row',
                      row_problem=(problem.line, problem.word))


def check(path, me, host, script_roots=None, accounts=None, processes=None, login_defs=None, start='/',
          owner_of=lane_io.owner_of, sudo=SUDO, timeout=TIMEOUT, tmux=TMUX, call=lane_io.call):
    """One pass over the lanes of the register at ``path``: a ``Report``, or ``lane_register.Unreadable``."""
    accounts, processes = accounts or lane_register.SystemAccounts(), processes or Processes()
    script_roots = tuple(script_roots or lane_register.SCRIPT_ROOTS)
    register = lane_register.load(path, me, host, accounts, script_roots, login_defs or lane_register.LOGIN_DEFS, start,
                                  owner_of)
    rows = register.rows
    states = {row.line: launcher_state(register, row, me, script_roots, start, owner_of) for row in rows}
    hidden, looks = look([(row.user, row.uid) for row in rows], me, processes, sudo, timeout, tmux, call)
    serving = {one.owner for one in processes.all().values() if one.comm == SERVER and not one.zombie}
    if hidden:
        serving &= {me}                                        # nothing is said of anybody else
    findings = [*_of_rows(rows, looks, states, serving, me, hidden), *_of_sessions(rows, looks),
                *_of_servers(serving, rows, accounts), *scan(rows, me, script_roots, start, owner_of),
                *_not_checked(register, looks, hidden)]
    return Report(host, len(rows), len(looks), findings)


def to_send(findings):
    """The findings an event is due for, in the order they are to be sent.

    Everything about registered lanes goes before any EXTRA. A session with no row is ONE event: its EXTRA has
    ``launcher: none`` and stands for its NO-LAUNCHER too. A user gets at most ``EXTRA_EVENTS`` of them: with
    more sessions the last one is ``more-extra``, whose subkey changes when a new name is among the rest."""
    chosen, extra = [], {}
    unlisted = {(one.user, one.name) for one in findings if one.word == 'EXTRA' and one.name is not None}
    for one in sorted(findings, key=lambda one: SENT.index(one.word)):
        if one.word == 'EXTRA':
            extra.setdefault(one.user, []).append(one)
        elif one.word != 'NO-LAUNCHER' or (one.user, one.name) not in unlisted:
            chosen.append(one)
    for user, found in extra.items():
        if len(found) > EXTRA_EVENTS:
            rest = sorted(one.name for one in found[EXTRA_EVENTS - 1:])                  # the real names
            digest = hashlib.sha256(b''.join(name + b'\n' for name in rest)).hexdigest()[:16]
            found = found[:EXTRA_EVENTS - 1] + [Finding(
                'EXTRA', user, '%d more sessions with no row' % len(rest), user,
                evidence={'state': 'more-extra', 'count': len(rest), 'subkey': 'more-extra:' + digest})]
        chosen.extend(found)
    return chosen


# --------------------------------------------------------------------------------- the command line

NOTHING = 'Nothing was checked.'


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '%s: %s. %s\n' % (self.prog, message, NOTHING))


def _folder(value):
    if not lane_io.plain_path(value):
        raise argparse.ArgumentTypeError('%r is not an absolute path in its plain form' % value)
    return value


def main(arguments=None, out=None, me=None, host=None, **doors):
    """The program; its exit code. ``doors`` are options of ``check`` that only the tests set."""
    parser = Arguments(prog='lane_check.py', allow_abbrev=False,
                       description='Compare the lane register with the tmux sessions of this host. It only reads.')
    parser.add_argument('--register', required=True, metavar='FILE', help='the lane register of the user who runs this')
    parser.add_argument('--script-root', action='append', type=_folder, metavar='DIR',
                        help='where the run scripts and prompts are; may be repeated (default: /usr/local/share/orchestra)')
    given, out = parser.parse_args(arguments), out or sys.stdout
    if lane_register is None:
        parser.error('lane_register.py is not beside this program')
    if not sys.platform.startswith('linux'):
        parser.error('this check reads /proc and runs on Linux only')
    host = clean(os.fsencode(host or os.uname().nodename.partition('.')[0]))
    try:
        report = check(given.register, os.getuid() if me is None else me, host, given.script_root, **doors)
    except lane_register.Unreadable as error:
        refused = Finding('CANNOT-CHECK', shown_path(error.path), 'register-unreadable (%s)' % error.reason, path=error.path,
                          reason='register-unreadable')
        out.write(line_of(refused, host) + '\n')
        sys.stderr.write('lane_check.py: the lane register cannot be used. %s\n' % NOTHING)
        return 2
    for line in report.lines():
        out.write(line + '\n')
    return 1 if report.findings else 0


if __name__ == '__main__':
    sys.exit(main())
