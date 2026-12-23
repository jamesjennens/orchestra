"""The lane register: one line per lane, ``user session [key=value ...] [free note]`` (kittrial-libn).

A library with no command line. It reads ``~/lane-register.txt`` and says for every line either what the
lane is or what is wrong with it: a bad row is never skipped in silence. It never writes anything.

A row is acted on only if its user is a lane account of this host. Its paths count only if they are in
their place: the launcher in the owner's launcher folder, ``run`` and ``role`` below a script root.
Nothing here imports a POSIX-only module at module level.
"""
import re

import lane_io

NAME = 'lane-register.txt'
LAUNCH_FOLDER = '.orchestra/lanes/launch'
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
#: With one of these the row is never acted on: no call as that user, none of its files opened.
NEVER_ACTED_ON = ('bad-line', 'no-such-user', 'root-user', 'system-user', 'other-host')


class Unreadable(Exception):
    """The register as a whole cannot be used. ``reason``: a word of ``lane_io.Refused``, or
    ``too-many-rows`` or ``no-such-user``."""

    def __init__(self, reason, path):
        Exception.__init__(self, '%s cannot be used as the lane register: %s' % (path, reason))
        self.reason, self.path = reason, path


class Problem:
    """What is wrong with one line. ``user`` and ``session`` are None if they could not be read."""

    def __init__(self, line, word, user=None, session=None, field=None):
        self.line, self.word, self.user, self.session, self.field = line, word, user, session, field


class Row:
    """One lane. A key that is absent, or whose value is bad, is None; an absent ``gap`` is 60."""

    def __init__(self, line, user, session, uid, home):
        self.line, self.user, self.session, self.uid, self.home = line, user, session, uid, home
        self.host = self.launcher = self.boot = self.bypass = self.agent = self.run = self.role = None
        self.gap = GAP

    @property
    def expected(self):
        """Expected after a boot. Only ``boot=no`` says otherwise, so no lane is missed because a key is."""
        return self.boot != 'no'

    @property
    def bypass_word(self):
        return self.bypass or 'unknown'


class Register:
    """``rows``: the lanes that may be acted on. ``problems``: everything that is wrong, line by line."""

    def __init__(self, path, rows, problems):
        self.path, self.rows, self.problems = path, rows, problems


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
    launch_folder = _home(owner, accounts, path) + '/' + LAUNCH_FOLDER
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

        def problem(word, field=None):
            problems.append(Problem(number, word, user, session, field))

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
                word = _place(key, value, launch_folder, script_roots, owner, start, owner_of)
                if word:
                    problem(word, key)
                else:
                    setattr(row, key, value)
            else:
                good, value = _value(key, value)
                if good:
                    setattr(row, key, value)
                else:
                    problem('bad-value', key)
        rows.append(row)
    return Register(path, rows, problems)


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
    """The problem word of a path, or None. Only the folders above a script are opened, never the script."""
    if not lane_io.plain_path(value):
        return 'outside-folder'
    folder, _, name = value.rpartition('/')
    if key == 'launcher':
        return None if folder == launch_folder and LAUNCHER.fullmatch(name) else 'outside-folder'
    if not any(lane_io.plain_path(root) and value.startswith(root + '/') for root in script_roots):
        return 'outside-folder'
    try:
        lane_io.look(value, owner, start=start, owner_of=owner_of)
    except lane_io.Refused as error:
        if error.reason in ('unsafe-folder', 'symlink', 'not-directory'):
            return 'unsafe-folder'
        if error.reason in ('no-such-file', 'parent-missing'):
            return 'no-such-file'
        # no-permission and io-error: nothing is known against the row. Opening the file says it again.
    return None
