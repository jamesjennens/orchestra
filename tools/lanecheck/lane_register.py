"""The lane register: one line per lane, ``user session [key=value ...] [free note]`` (kittrial-libn).

A library with no command line. It reads ``~/lane-register.txt`` and says for every line either what the
lane is or what is wrong with it: a bad row is never skipped in silence. It never writes anything.
``briefs`` knows how a prompt or a run script names one task or brief.

A row is acted on only if its user is a lane account of this host. Its paths count only if they are in
their place: the launcher in the owner's launcher folder, ``run`` and ``role`` below a script root.
Nothing here imports a POSIX-only module at module level.
"""
import re
import shlex
import stat

import lane_io

NAME = 'lane-register.txt'
LAUNCH_FOLDER = '.orchestra/lanes/launch'
PROGRAM = '.orchestra/lanes/lane_launcher.py'
SCRIPT_ROOTS = ('/usr/local/share/orchestra',)
LOGIN_DEFS = '/etc/login.defs'
UID_MIN = 1000
MAX_ROWS = 200
GAP = 60
MAX_GAP = 3600

USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}')
SESSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
FIELD = re.compile(r'([A-Za-z_][A-Za-z0-9_-]*)=(.*)', re.DOTALL)
LAUNCHER = re.compile(r'[A-Za-z0-9_-]{1,64}\.sh')
AGENT = re.compile(r'[A-Za-z0-9_.+-]{1,64}')
KEYS = ('host', 'launcher', 'boot', 'bypass', 'agent', 'run', 'role', 'gap')
#: What a row must say before a launcher is made from it, or its lane is started.
NEEDED = ('host', 'boot', 'bypass', 'agent', 'launcher', 'run', 'role')
#: What names ONE task or brief in a prompt or a run script. A placeholder (``TASK-<item>.md``), a wildcard and
#: ordinary words ("take one task at a time") do not match.
BRIEFS = tuple(re.compile(pattern, re.ASCII) for pattern in (
    # TASK- or BRIEF- and a specific name
    r'(?<![A-Za-z0-9_])(?:TASK|BRIEF)-[A-Za-z0-9][A-Za-z0-9._-]*'
    r'(?:(?<=\.md)(?![A-Za-z0-9_*?$\[{])|(?<=\.txt)(?![A-Za-z0-9_*?$\[{])|(?![A-Za-z0-9._*?$<>{\[-]))',
    # the same in lowercase, if the name has a digit or an ending
    r'(?i)(?<![A-Za-z0-9_-])(?:task|brief)-(?=[a-z._-]*[0-9]|[a-z0-9._-]*\.(?:md|txt))[a-z0-9][a-z0-9._-]*'
    r'(?:(?<=\.md)(?![a-z0-9_*?$\[{])|(?<=\.txt)(?![a-z0-9_*?$\[{])|(?![a-z0-9._*?$<>{\[-]))',
    # a path from /, ~ or a variable to a task or brief file
    r'(?i)(?:~|\$[a-z0-9_]+|\$\{[a-z0-9_]+\}|(?<![a-z0-9_.*>}\]-]))/'
    r'(?:(?:[a-z0-9._-]+|\$[a-z0-9_]+|\$\{[a-z0-9_]+\})/)*'
    r'(?:task|brief)(?:[a-z0-9._-]*\.(?:md|txt)(?![a-z0-9_*?$\[{])|'
    r'(?:[0-9._-][a-z0-9._-]*)?(?![a-z0-9._*?$<>{\[/-]))',
    # a relative path to one, with its ending
    r'(?i)(?<![a-z0-9_./*>}\]$-])[a-z0-9._-]+/(?:[a-z0-9._-]+/)*'
    r'(?:task|brief)[a-z0-9._-]*\.(?:md|txt)(?![a-z0-9_*?$\[{])',
))
#: A line is searched in pieces, so that one odd line cannot make the search slow.
PIECE, OVERLAP = 2048, 512
#: With one of these the row is never acted on: no call as that user, none of its files opened.
NEVER_ACTED_ON = ('bad-line', 'no-such-user', 'root-user', 'system-user', 'other-host')


class Unreadable(Exception):
    """The register as a whole cannot be used. ``reason``: a word of ``lane_io.Refused``, or
    ``too-many-rows`` or ``no-such-user``."""

    def __init__(self, reason, path):
        Exception.__init__(self, '%s cannot be used as the lane register: %s' % (path, reason))
        self.reason, self.path = reason, path


class Problem:
    """What is wrong with one line. ``user`` and ``session`` are None if they could not be read.

    ``word`` is one of a few. If a folder on the way to a script is at fault, ``reason`` says how, in the words
    of ``lane_io.Refused`` (a script root that is absent is ``parent-missing``), and ``path`` is the script."""

    def __init__(self, line, word, user=None, session=None, field=None, reason=None, path=None):
        self.line, self.word, self.user, self.session, self.field = line, word, user, session, field
        self.reason, self.path = reason, path


class Row:
    """One lane. A key that is absent, or whose value is bad, is None; an absent ``gap`` is 60.

    ``unfit`` has ``run`` or ``role`` if a lane may not be started from it: ``symlink`` or ``not-regular`` if it
    is no plain file, ``unsafe-file`` if it is of neither root nor the owner, or if its group or others can
    write it. The path is kept: the check still reads the file for briefs."""

    def __init__(self, line, user, session, uid, home):
        self.line, self.user, self.session, self.uid, self.home = line, user, session, uid, home
        self.host = self.launcher = self.boot = self.bypass = self.agent = self.run = self.role = None
        self.gap, self.unfit = GAP, {}

    @property
    def expected(self):
        """Expected after a boot. Only ``boot=no`` says otherwise, so no lane is missed because a key is."""
        return self.boot != 'no'

    @property
    def bypass_word(self):
        return self.bypass or 'unknown'


class Register:
    """``rows``: the lanes that may be acted on. ``problems``: everything that is wrong, line by line.
    ``home`` is the home folder of the register's owner."""

    def __init__(self, path, rows, problems, home):
        self.path, self.rows, self.problems, self.home = path, rows, problems, home

    def launchable(self, row):
        """May a launcher be made and started from this row? Only from a whole row that is there once, has no
        problem and names files that are fit. A row of another host for the same lane is no second row."""
        return not self.row_faults(row) and not self.file_faults(row)

    def row_faults(self, row):
        """What is wrong with the row itself, as texts: its problems, a second row, and what it does not say."""
        faults = ['line %d: %s' % (problem.line, ' '.join(word for word in (problem.reason or problem.word, problem.field) if word))
                  for problem in self.problems
                  if (problem.user, problem.session) == (row.user, row.session) and problem.word not in NEVER_ACTED_ON]
        return faults + ['no %s=' % key for key in NEEDED if getattr(row, key) is None]

    def file_faults(self, row):
        """Which of its two files is not fit, as texts."""
        return ['%s is %s' % fault for fault in sorted(row.unfit.items())]


class SystemAccounts:
    """The account database of this host."""

    def by_name(self, name):
        """(uid, home), or None."""
        import pwd
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            return None
        return entry.pw_uid, entry.pw_dir

    def by_uid(self, uid):
        """(name, home), or None."""
        import pwd
        try:
            entry = pwd.getpwuid(uid)
        except KeyError:
            return None
        return entry.pw_name, entry.pw_dir


def register_path(owner, accounts=None):
    """``lane-register.txt`` in the home the account database gives for ``owner``."""
    return _home(owner, accounts or SystemAccounts(), NAME) + '/' + NAME


def _home(owner, accounts, path):
    entry = accounts.by_uid(owner)
    if entry is None:
        raise Unreadable('no-such-user', path)
    return entry[1].rstrip('/')


def launcher_text(home, user, session, script_roots):
    """The whole text of a generated launcher. It holds no rule: ``start`` reads the row again each time."""
    words = ['/usr/bin/python3', '-I', home + '/' + PROGRAM, 'start']
    for root in script_roots:
        words += ['--script-root', root]
    words += ['--user', user, '--session', session]
    return ('#!/bin/sh\n'
            '# Made by lane_launcher.py from the register row of %s. Do not edit it: change the row and make it again.\n'
            '[ "$#" -eq 0 ] || { echo \'this launcher takes no arguments\' >&2; exit 2; }\n'
            'exec %s\n' % (session, ' '.join(shlex.quote(word) for word in words)))


def uid_min(path, owner, start='/', owner_of=lane_io.owner_of):
    """The host's UID_MIN, or 1000 if login.defs cannot be read, can be changed by others or has
    no such number."""
    try:
        lines = lane_io.read_file(path, owner, start=start, file_owners=(0, owner), owner_of=owner_of).splitlines()
    except lane_io.Refused:
        return UID_MIN
    found = UID_MIN
    for words in (line.split() for line in lines):
        if len(words) >= 2 and words[0] == b'UID_MIN' and re.fullmatch(rb'[0-9]{1,10}', words[1]):
            found = int(words[1])
    return found


def load(path, owner, host, accounts=None, script_roots=SCRIPT_ROOTS, login_defs=LOGIN_DEFS, start='/',
         owner_of=lane_io.owner_of):
    """The ``Register`` at ``path``, or ``Unreadable``. ``host`` is the short name of this host."""
    accounts = accounts or SystemAccounts()
    home = _home(owner, accounts, path)
    launch_folder = home + '/' + LAUNCH_FOLDER
    try:
        data = lane_io.read_file(path, owner, start=start, file_owners=(owner,), owner_of=owner_of)
    except lane_io.Refused as error:
        raise Unreadable(error.reason, path) from None
    # Split as bytes: str would also split at characters that are no white space to other readers.
    lines = [(number, line.split()) for number, line in enumerate(data.split(b'\n'), 1) if line.strip()]
    if len(lines) > MAX_ROWS:
        raise Unreadable('too-many-rows', path)
    least = uid_min(login_defs, owner, start, owner_of)
    rows, problems, seen = [], [], set()
    for number, raw in lines:
        words = [word.decode('utf-8', 'replace') for word in raw]
        user, session = (words + [''])[:2]
        user = user if USER.fullmatch(user) else None
        session = session if SESSION.fullmatch(session) else None

        def problem(word, field=None, reason=None, path=None):
            problems.append(Problem(number, word, user, session, field, reason, path))

        if user is None or session is None:
            problem('bad-line')
            continue
        fields = _fields(words[2:])
        if any(key == 'host' and value != host for key, value in fields):
            problem('other-host', 'host')
            continue
        account = accounts.by_name(user)
        if account is None or account[0] == 0 or account[0] < least:
            problem('no-such-user' if account is None else 'root-user' if account[0] == 0 else 'system-user')
            continue
        if (user, session) in seen:
            problem('duplicate-row')
            continue
        seen.add((user, session))
        row = Row(number, user, session, *account)
        given = [key for key, _ in fields]
        twice = sorted(key for key in KEYS if given.count(key) > 1)
        for key in twice:                                      # said twice: neither is believed
            problem('bad-value', key)
        for key, value in fields:
            if key in twice:
                continue
            if key not in KEYS:
                problem('unknown-key', key if AGENT.fullmatch(key) else None)
            elif key in ('launcher', 'run', 'role'):
                word, reason = _place(key, value, launch_folder, script_roots, owner, start, owner_of)
                if word:
                    problem(word, key, reason, value if reason else None)
                else:
                    setattr(row, key, value)
                    if reason:
                        row.unfit[key] = reason
            else:
                good, value = _value(key, value)
                if good:
                    setattr(row, key, value)
                else:
                    problem('bad-value', key)
        rows.append(row)
    given = [row.launcher for row in rows]
    for row in rows:                                           # two lanes, one file: one would replace the other's launcher
        if row.launcher is not None and given.count(row.launcher) > 1:
            problems.append(Problem(row.line, 'duplicate-launcher', row.user, row.session, 'launcher'))
            row.launcher = None
    problems.sort(key=lambda one: one.line)
    return Register(path, rows, problems, home)


def briefs(data):
    """[(line number, name)]: every place in ``data``, bytes, that names one task or brief, in order.

    Matches that overlap are one place. The patterns see what stands before a piece, and a match that the end
    of a piece may have cut is left to the next piece, so a piece finds nothing the whole line has not."""
    places = []
    for number, line in enumerate(data.decode('latin-1').split('\n'), 1):
        spans = set()
        for begin in range(0, max(len(line) - OVERLAP, 1), PIECE - OVERLAP):
            end = min(begin + PIECE, len(line))
            for pattern in BRIEFS:
                for match in pattern.finditer(line, begin, end):
                    if match.end() < end or end == len(line) or match.start() < end - OVERLAP:
                        spans.add(match.span())
        merged = []
        for first, last in sorted(spans):
            if merged and first < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], last)
            else:
                merged.append([first, last])
        places.extend((number, line[first:last].rstrip('.')) for first, last in merged)
    return places


def _fields(words):
    """The key=value words before the first word that is none. The free note begins there."""
    fields = []
    for word in words:
        match = FIELD.fullmatch(word)
        if not match:
            break
        fields.append(match.groups())
    return fields


def _value(key, value):
    if key in ('boot', 'bypass'):
        return value in ('yes', 'no'), value
    if key == 'gap':
        good = re.fullmatch(r'[0-9]{1,4}', value) and int(value) <= MAX_GAP
        return bool(good), int(value) if good else None
    if key == 'agent':
        names = tuple(value.split(','))
        return all(AGENT.fullmatch(name) for name in names) and (names == ('none',) or 'none' not in names), names
    return True, value                                         # host, compared already


def _place(key, value, launch_folder, script_roots, owner, start, owner_of):
    """(problem word, reason) of a path; both None if it is in its place and fit to be used, as far as is known.

    Only the folders above a script are opened, never the script. A script that is no plain file, or that somebody
    else could have changed, has a reason and no word: that is no fault of the row's."""
    if not lane_io.plain_path(value):
        return 'outside-folder', None
    folder, _, name = value.rpartition('/')
    if key == 'launcher':
        return None if folder == launch_folder and LAUNCHER.fullmatch(name) else 'outside-folder', None
    if not any(lane_io.plain_path(root) and value.startswith(root + '/') for root in script_roots):
        return 'outside-folder', None
    try:
        info = lane_io.look(value, owner, start=start, owner_of=owner_of)
    except lane_io.Refused as error:
        if error.reason in ('unsafe-folder', 'symlink', 'not-directory'):
            return 'unsafe-folder', error.reason
        if error.reason in ('no-such-file', 'parent-missing'):
            return 'no-such-file', None if error.reason == 'no-such-file' else error.reason
        # no-permission and io-error: nothing is known against the row. Opening the file says it again.
        return None, None
    if not stat.S_ISREG(info.st_mode):
        return None, 'symlink' if stat.S_ISLNK(info.st_mode) else 'not-regular'
    return None, None if lane_io.safe_file(value, info, (0, owner), owner_of) else 'unsafe-file'
