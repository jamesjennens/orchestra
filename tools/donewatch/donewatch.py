#!/usr/bin/env python3
"""Reference DONE watch (kittrial-5bb.754): a program the host runs, not a service the kit runs.

A PM registers the marker files a lane will write when it finishes (``DONE-<tag>``) or is blocked
(``BLOCKED-<tag>.md``, ``QUESTION-<tag>``...), and this program reports each one once, when it appears. The lanes
run as other Unix users, so it looks with exactly ONE privileged call per lane user per pass, for any number of
markers::

    sudo -n -u USER -- /usr/bin/stat --printf='%f %Y %n\\n' -- ROOT DIRS... MARKERS...

``stat`` without ``-L`` only lstats: it follows no link in the final component, opens no file, runs nothing and
writes nothing. For its OWN user it runs no program: a forked child of this one walks down from the root, one descriptor
at a time, through no link and into no folder with another device number than the root's, and only from a root shown to
be that user's. That is a device boundary, not a mount boundary: a bind mount from the same device passes it, and
markers are not checked for it. The child has the same time limit as a call.

A watch that fired, went stale (by this program's own clock) or found the wrong kind of file is pruned in the same
pass. Hard caps refuse a new watch with a sentence; nothing is ever dropped silently. Each pass writes one line, plus
one per fired or pruned watch, to stdout and to a bounded log beside the config: never to syslog or journald.

No shell is built: every call is an argument list with ``shell=False``, the two programs are fixed here (the config
cannot name one), and every path matches a closed pattern under the roots the config names for that user. A call's
output is bounded while it is read, and it counts only when it is whole. Nothing here imports a POSIX-only module at
module level.
"""
import argparse
import bisect
import calendar
import collections
import contextlib
import copy
import errno
import hashlib
import itertools
import json
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time

#: The interval between passes has a floor, as the nudge supervisor's POLL_FLOOR does; each pass costs calls.
INTERVAL_FLOOR = 60
DEFAULT_INTERVAL = 300
INTERVAL_MAX = 86400
#: What the config may lower; it may never raise one above its ceiling.
DEFAULTS = {'watches': 100, 'markers': 400, 'users': 8, 'arg_bytes': 32768}
CEILINGS = {'watches': 250, 'markers': 1000, 'users': 16, 'arg_bytes': 32768}
MAX_SIBLINGS = 3
TTL_DEFAULT_HOURS, TTL_MIN_HOURS, TTL_MAX_HOURS = 24, 1, 168
LOG_MAX_BYTES = 256 * 1024
CALL_TIMEOUT = 15
KILL_WAIT = 1
#: How long a wait that is masked goes on before it asks again whether an interrupt is pending.
POLL = 0.1
OUTPUT_LIMIT = 256 * 1024
STATE_SCHEMA = 1
#: A registration time is from 2020-01-01T00:00:00Z to a day ahead of the clock.
REGISTERED_MIN, REGISTERED_AHEAD = 1577836800, 86400
ROOT_MAX_BYTES = 256
MAX_SEGMENTS = 3
#: The only programs this program ever runs. The config cannot name one.
SUDO, STAT = '/usr/bin/sudo', '/usr/bin/stat'
#: Linux lists a process's threads here, those that Python does not know too.
THREADS = '/proc/self/task'
PRINTF = '--printf=%f %Y %n\\n'
ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}

CONFIG_FIELDS = {'users', 'limits'}
STATE_NAME, LOG_NAME, LOCK_NAME, RUN_LOCK_NAME = ('donewatch.state.json', 'donewatch.log', 'donewatch.lock',
                                                 'donewatch.run.lock')

#: Register mode (kittrial-wxae): the config has a member ``register``. Its fields and caps are its own.
REGISTER_FIELDS = {'register', 'users', 'limits', 'marker_list', 'marker_seen', 'lane_register', 'ttl_hours'}
REGISTER_DEFAULTS = {'lines': 500, 'users': 20, 'arg_bytes': 32768}
REGISTER_CEILINGS = {'lines': 500, 'users': 20, 'arg_bytes': 32768}
MIGRATION_FIELDS = ('marker_list', 'marker_seen', 'lane_register')
#: The root-owned copy of donewatch_list.py. Its call per lane user names at most so many folders.
LIST_HELPER = '/usr/local/libexec/orchestra-donewatch-list'
CALL_FOLDERS = 512
REGISTER_MAX_BYTES = 1024 * 1024
LINE_MAX_BYTES = 700
#: Why a line is refused: the closed set, each with the sentence that ``add`` gives.
LINE_REASONS = {
    'bad-line': 'that is not one line of three plain fields',
    'unknown-user': 'that is not a configured lane user',
    'bad-path': 'the folder is not an absolute plain path (letters, digits, . _ - only; no ..)',
    'outside-roots': 'the folder must be 1 to %d plain folders below a root configured for that user' % MAX_SEGMENTS,
    'bad-tag': 'the DONE marker must be named DONE-<tag> (letters, digits, . _ -)',
    'no-lane-row': 'that user has no row in the lane register',
    'over-cap': 'the register holds as many lines as are watched',
    'over-user-call': 'the call for that user is full'}
FROM_REGISTER, FROM_MIGRATION = 'register', 'migration-list'

#: The events files of register mode, their lock, and what is remembered beside them.
EVENTS_NAME, EVENTS_LOCK_NAME = 'donewatch.events.jsonl', 'donewatch.events.lock'
OLD_EVENTS_NAME = EVENTS_NAME + '.1'
PROGRESS_NAME, MEMORY_NAME, READ_NAME = 'donewatch.v2.state.json', 'donewatch.emit.json', 'donewatch.read.json'
#: ``run`` starts a new file at the first size; past the second one nobody writes.
EVENTS_ROTATE, EVENTS_STOP = 48 * 1024 * 1024, 64 * 1024 * 1024
EVENT_MAX_BYTES = 8 * 1024
REPORT_MAX_BYTES = 8 * 1024
PIECE = 256 * 1024
#: The largest state that is written, and so the largest that is read.
PROGRESS_MAX_BYTES = 64 * 1024 * 1024
EVENTS_VERSION, PROGRESS_SCHEMA = 1, 2
HOUR = 3600
BUDGET = 12
KEYS_MAX = 4096
MARKER_KINDS = ('MARKER', 'DONE-IN-WRONG-FOLDER')
DROP_KINDS = ('WATCH-REMOVED', 'WATCH-STALE')
#: Who reports what. ``emit`` takes the kinds of ``lane-check``, without the one that only it writes.
KINDS = {
    'watcher': MARKER_KINDS + DROP_KINDS + (
        'OUT-FOLDER-CHANGED', 'CANNOT-CHECK', 'LOOP-STOPPED', 'REGISTER-REFUSED', 'SLOW-PASS', 'GLOB-UNAVAILABLE',
        'WATCHER-GAP', 'EVENTS-NEAR-CAP', 'RATE-LIMITED'),
    'lanesup': ('BLOCKED-ON-DIALOG', 'IDLE-WITH-OPEN-TASK', 'REARMED-ON-QUESTION', 'CANNOT-CHECK'),
    'lane-check': ('LANE-MISSING', 'LANE-EXTRA', 'LANE-STALE', 'LANE-STALE-PROMPT', 'LANE-NO-LAUNCHER', 'LANE-OK',
                   'CANNOT-CHECK', 'RATE-LIMITED')}
#: Why something could not be checked: the closed set.
CHECK_REASONS = {
    # the call
    'route-failed', 'call-timeout', 'call-outstanding', 'bad-output', 'pass-deadline', 'deadline', 'output-full',
    'over-fallback-cap',
    # a folder or a marker
    'too-many-entries', 'bad-name', 'symlink', 'not-directory', 'not-regular', 'no-permission', 'parent-missing',
    'too-deep', 'io-error',
    # the watcher's own inputs
    'register-unreadable', 'read-unreadable', 'events-replaced', 'beat-unreadable', 'spool-unreadable', 'spool-gap',
    'lanesup-silent',
    # the readers on the lane's side
    'state-missing', 'state-stale', 'state-unreadable', 'state-other-task', 'pane-blocked', 'pane-unknown', 'no-pane',
    'pane-error', 'send-locked', 'rearm-missing',
    # the lane check
    'register-row', 'proc-hidden', 'file-too-large', 'unsafe-folder', 'unsafe-file'}

USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}', re.ASCII)
SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
DONE = re.compile(r'DONE-[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
SIBLING = re.compile(r'(?:BLOCKED|QUESTION|QUESTIONS)-[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
#: A name in the migration list. A sibling may carry more than its tag, so it is longer, as in donewatch_list.py.
LISTED = re.compile(r'(DONE|BLOCKED|QUESTION|QUESTIONS)-([A-Za-z0-9][A-Za-z0-9._-]{0,95})', re.ASCII)
WATCH_ID = re.compile(r'w-[0-9a-f]{12}', re.ASCII)
LINE_ID = re.compile(r'r-[0-9a-f]{12}', re.ASCII)
GENERATION = re.compile(r'[0-9a-f]{16}', re.ASCII)
TOKEN = re.compile(r'([0-9a-f]{16}):([0-9]{1,18})', re.ASCII)
STAMP = re.compile(r'(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)Z', re.ASCII)
PLAIN = re.compile(r'[ -~]*')
MEMBER = re.compile(r'[a-z][a-z0-9_]{0,31}', re.ASCII)
RECORD = re.compile(rb'([0-9a-f]{1,8}) ([0-9]{1,19}) (/.*)')
#: What the two fields of a record may hold; anything else did not come from a working stat.
MTIME_MAX = 2 ** 63 - 1
MODE_MAX = 0o177777
FILE_TYPES = {stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFIFO, stat.S_IFSOCK, stat.S_IFCHR, stat.S_IFBLK}


class Refused(Exception):
    """The program will not start, or will not add a watch: the sentence says why."""


class EventsFull(Refused):
    """The events file has reached its last size: nothing more is written until a new file is begun."""


class NotLaunched(Exception):
    """No process was started for a call: the user's last one still runs, or something broke before the start.

    Or no child was made for a look. A text, if there is one, says why, for a line of the log.
    """


class Unsure(Exception):
    """Something broke in this program during a call, or as it was started: no evidence. The text says what."""


def effective_interval(seconds):
    return max(INTERVAL_FLOOR, int(seconds))


def closed_path(path):
    """True for an absolute path whose every component is a closed segment: no shell, glob, space or ``..``."""
    if not isinstance(path, str) or not path.startswith('/') or len(path) > ROOT_MAX_BYTES * 2:
        return False
    parts = path[1:].split('/')
    return all(SEGMENT.fullmatch(part) for part in parts)  # so it is ASCII, and its length is its bytes


def shown(text, limit=40):
    """Text this program did not write, safe for one line: printable ASCII only, cut short."""
    safe = ''.join(c if ' ' <= c <= '~' else '?' for c in text[:limit])
    return safe + ('...' if len(text) > limit else '')


def stamp(now):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))


def diagnosis(error):
    """What broke in this program, for one short line: the type of the error, and the last place in this file.

    The error's own text may be long and may hold anything, so it is left out, unless this program wrote it.
    """
    if isinstance(error, (NotLaunched, Unsure)) and error.args:
        return shown(str(error), 100)
    place, trace = '', error.__traceback__
    while trace:
        code = trace.tb_frame.f_code
        if code.co_filename == diagnosis.__code__.co_filename:
            place = ' at %s:%d' % (code.co_name, trace.tb_lineno)
        trace = trace.tb_next
    number = errno.errorcode.get(error.errno) if isinstance(error, OSError) else None
    return shown(type(error).__name__) + (' ' + number if number else '') + shown(place, 80)


# ----------------------------------------------------------------------------------------------- private files

def open_private(path, flags=os.O_RDONLY, what='the config file', create=False, exact=False):
    """Open one of this program's own files without following a link; judge it by fstat of the SAME descriptor.

    With ``exact`` its mode must be 600 and nothing else; without, its group and others must have no access.
    """
    if os.name != 'posix':
        raise Refused('the permissions of %s cannot be checked on this system' % what)
    flags |= os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise Refused('%s is a symbolic link; give the file itself' % what)
        if error.errno == errno.ENOENT and not create:
            raise
        raise Refused('%s cannot be opened' % what)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused('%s is not a regular file' % what)
        if info.st_mode & 0o077:
            raise Refused('%s is readable by its group or others; run chmod 600 on it' % what)
        if info.st_uid != os.getuid():
            raise Refused('%s belongs to another user' % what)
        if exact and stat.S_IMODE(info.st_mode) != 0o600:
            raise Refused('the mode of %s is not 600; run chmod 600 on it' % what)
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_home(folder):
    """The folder of the config also holds the locks, the state and the log: only its owner may change its names.

    The caller gives a resolved path, so a link here means that it was swapped after that.
    """
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        raise
    except OSError:
        raise Refused('the config folder cannot be checked')
    if not stat.S_ISDIR(info.st_mode):
        raise Refused('the config folder is not a folder')
    if info.st_uid != os.getuid():
        raise Refused('the config folder belongs to another user')
    if info.st_mode & 0o022:
        raise Refused('the config folder is writable by its group or others; run chmod 700 on it')


def read_json(path, what, limit=4 * 1024 * 1024):
    fd = open_private(path, what=what)
    with os.fdopen(fd, 'rb') as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise Refused('%s is too large' % what)
    return strict_json(raw, what)


def strict_json(raw, what):
    """The document in these bytes, or a refusal. What the default decoder lets pass in silence is refused too."""
    def members(pairs):
        found = dict(pairs)
        if len(found) != len(pairs):  # the default decoder would keep the last one and lose the others
            raise Refused('%s gives one member twice' % what)
        return found

    def constant(_):
        raise Refused('%s holds NaN or Infinity, which are not JSON' % what)
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=members, parse_constant=constant)
    except ValueError:
        raise Refused('%s is not valid JSON' % what)
    except RecursionError:
        raise Refused('%s is nested too deeply' % what)


def _fcntl():
    import fcntl  # imported here, lazily: the module imports on every platform
    return fcntl


@contextlib.contextmanager
def file_lock(path, blocking=True, busy='another donewatch holds the lock', shared=False):
    fd = open_private(path, os.O_RDWR, what='the lock file', create=True)
    try:
        fcntl = _fcntl()
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise Refused(busy)
            raise
        yield
    finally:
        os.close(fd)


# --------------------------------------------------------------------------------------------------- config

def load_config(path):
    document = read_json(path, 'the config file')
    if not isinstance(document, dict):
        raise Refused('the config must be a JSON object')
    if 'register' in document:
        return load_register_config(document)
    check_fields(document, CONFIG_FIELDS)
    limits = checked_limits(document, DEFAULTS, CEILINGS)
    return {'users': checked_users(document, limits['users']), 'limits': limits}


def check_fields(document, fields):
    unknown = sorted(set(document) - fields)
    if unknown:
        raise Refused('the config has an unknown field: %s' % ', '.join(shown(key) for key in unknown[:3]))


def checked_limits(document, defaults, ceilings):
    limits = dict(defaults)
    given = document.get('limits', {})
    if not isinstance(given, dict):
        raise Refused('the config limits must be an object')
    for key, value in given.items():
        if key not in ceilings:
            raise Refused('the config limits have an unknown field: %s' % (key if USER.fullmatch(key) else '?'))
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= ceilings[key]:
            raise Refused('the limit %s must be a whole number from 1 to %d (its ceiling)' % (key, ceilings[key]))
        limits[key] = value
    return limits


def checked_users(document, cap):
    users = document.get('users')
    if not isinstance(users, dict) or not users:
        raise Refused('the config needs users: each lane user with its roots')
    if len(users) > cap:
        raise Refused('the config names %d lane users; the cap is %d' % (len(users), cap))
    for user, roots in users.items():
        if not USER.fullmatch(user):
            raise Refused('a lane user name in the config is not a plain user name')
        if not isinstance(roots, list) or not roots:
            raise Refused('lane user %s needs a list of roots' % user)
        for root in roots:
            if not closed_path(root) or len(root) > ROOT_MAX_BYTES:
                raise Refused('a root of lane user %s is not an absolute plain path of at most %d bytes'
                              % (user, ROOT_MAX_BYTES))
    return users


def load_register_config(document):
    """The config of register mode. The migration files are None where the config names none."""
    if not sys.platform.startswith('linux'):
        raise Refused('register mode needs Linux')
    check_fields(document, REGISTER_FIELDS)
    limits = checked_limits(document, REGISTER_DEFAULTS, REGISTER_CEILINGS)
    config = {'users': checked_users(document, limits['users']), 'limits': limits,
              'ttl_hours': document.get('ttl_hours', TTL_DEFAULT_HOURS)}
    ttl = config['ttl_hours']
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not TTL_MIN_HOURS <= ttl <= TTL_MAX_HOURS:
        raise Refused('ttl_hours must be a whole number from %d to %d' % (TTL_MIN_HOURS, TTL_MAX_HOURS))
    named = [field for field in MIGRATION_FIELDS if field in document]
    if named and len(named) < len(MIGRATION_FIELDS):
        raise Refused('the config must give all of %s, or none' % ', '.join(MIGRATION_FIELDS))
    for field in ['register'] + named:
        path = document[field]
        if not isinstance(path, str) or not re.fullmatch(r'/[ -~]{1,511}', path) or '..' in path.split('/'):
            raise Refused('%s must be an absolute path, in printable ASCII and without ..' % field)
    if len({document[field] for field in ['register'] + named}) != 1 + len(named):
        raise Refused('the config gives one file for two of its fields')
    config['register'] = document['register']
    config.update((field, document.get(field)) for field in MIGRATION_FIELDS)
    return config


# ------------------------------------------------------------------------------------------------- the register

#: One line to watch. ``number`` is its place in the file it came from.
Line = collections.namedtuple('Line', 'user folder tag source number')
#: A line that is not watched. ``shown`` is safe to print; ``key`` tells two texts apart that are shown alike.
LineRefused = collections.namedtuple('LineRefused', 'source number reason shown key')
#: What one file says: its lines, each once; those refused, each text once; how often each line's text stands there, by
#: ID; whether its last line has no newline yet, and so was left for the next reading; and the Counted of the migration.
Reading = collections.namedtuple('Reading', 'lines refused copies unfinished counted')
#: A listed name that gave no line, for it was counted to ``tag``, though it could be the name of a task of its own.
Counted = collections.namedtuple('Counted', 'source number shown tag')


def line_text(line):
    return ' '.join((line.user, line.folder, line.tag))


def line_id(line):
    return 'r-' + hashlib.sha256(line_text(line).encode('ascii')).hexdigest()[:12]


def refuse_line(source, number, reason, raw):
    return LineRefused(source, number, reason, shown(raw.decode('latin-1')), hashlib.sha256(raw).hexdigest()[:12])


def open_listed(path, what, flags=os.O_RDONLY):
    """Open the register, or a file of the migration: this user's own regular file, that no other may write.

    Others may read it, for it holds no secret. It is judged by fstat of the same descriptor, and is never created.
    """
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Refused('%s %s' % (what, {errno.ELOOP: 'is a symbolic link; give the file itself',
                                        errno.ENOENT: 'does not exist'}.get(error.errno, 'cannot be opened')))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused('%s is not a regular file' % what)
        if info.st_uid != os.getuid():
            raise Refused('%s belongs to another user' % what)
        if info.st_mode & 0o022:
            raise Refused('%s is writable by its group or others; run chmod go-w on it' % what)
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_listed(path, what):
    with os.fdopen(open_listed(path, what), 'rb') as handle:
        try:
            raw = handle.read(REGISTER_MAX_BYTES + 1)
        except OSError:
            raise Refused('%s cannot be read' % what)
    if len(raw) > REGISTER_MAX_BYTES:
        raise Refused('%s is larger than %d bytes' % (what, REGISTER_MAX_BYTES))
    return raw


def whole_lines(raw):
    """``([(number, line)], unfinished)``. What follows the last newline is somebody's line in the making."""
    *whole, rest = raw.split(b'\n')
    return list(enumerate(whole, 1)), bool(rest)


def plain_fields(raw, count):
    """The fields of a line, or None if it is not ``count`` printable ones with one space between them."""
    fields = raw.decode('latin-1').split(' ')
    good = len(fields) == count and all(re.fullmatch('[!-~]+', field) for field in fields)
    return fields if good else None


def root_below(roots, folder):
    """The first of ``roots`` that ``folder`` lies 1 to 3 plain segments below, or None."""
    for root in roots:
        if folder.startswith(root + '/'):
            segments = folder[len(root) + 1:].split('/')
            if len(segments) <= MAX_SEGMENTS and all(SEGMENT.fullmatch(s) for s in segments):
                return root
    return None


def line_reason(users, user, folder, tag):
    """Why these three fields are no line of the register, or None."""
    if user not in users:
        return 'unknown-user'
    if not closed_path(folder):
        return 'bad-path'
    if not root_below(users[user], folder):
        return 'outside-roots'
    return None if SEGMENT.fullmatch(tag) else 'bad-tag'


def reading(source, found, refused, unfinished, counted=()):
    """A Reading from ``found``, all Lines in the order of the file, and ``refused``, all ``(number, reason, raw)``."""
    lines, copies, texts = {}, collections.Counter(), {}
    for line in found:
        lines.setdefault(line_id(line), line)
        copies[line_id(line)] += 1
    for number, reason, raw in refused:
        texts.setdefault(raw, refuse_line(source, number, reason, raw))
    return Reading(list(lines.values()), list(texts.values()), dict(copies), unfinished, list(counted))


def parse_register(raw, users):
    """The Reading of a register's text: ``user folder tag`` on each line."""
    whole, unfinished = whole_lines(raw)
    found, refused = [], []
    for number, text in whole:
        fields = plain_fields(text, 3)
        reason = line_reason(users, *fields) if fields else 'bad-line'
        if reason:
            refused.append((number, reason, text))
        else:
            found.append(Line(*fields, FROM_REGISTER, number))
    return reading(FROM_REGISTER, found, refused, unfinished)


def listed_tag(family, tag):
    """The tag of the task that a listed marker name belongs to, from the two groups of LISTED."""
    if family != 'DONE':
        tag = re.sub(r'\.md\Z', '', tag)
    if family.startswith('QUESTION'):
        tag = re.sub(r'\A[0-9]+[._-](?=.)|(?<=.)[._-][0-9]+\Z', '', tag)
    return tag


def plain_name(family, rest):
    """Is a listed name its task's tag behind BLOCKED or QUESTION, with or without .md? Then it can be no other's."""
    return family in ('BLOCKED', 'QUESTION') and rest in (listed_tag(family, rest), listed_tag(family, rest) + '.md')


def parse_markers(raw, seen, rows, users):
    """The Reading of a marker list, one marker path on each line; ``seen`` and ``rows`` are the two files beside it.

    A name belongs to a task, not to a folder. Each DONE gives a line, unless it is seen: then its task has ended. Any
    other name gives one too, unless listed_tag() gives exactly the tag of a DONE of its folder, seen or not, or of a
    line that is made already. line_of() is not asked: its longer names, as ``k1-r2``, can be the task's next round.
    """
    whole, unfinished = whole_lines(raw)
    skipped = {text for _, text in whole_lines(seen)[0]}
    with_row = {row.split()[0].decode('latin-1') for row in rows.split(b'\n') if len(row.split()) > 1}
    folders, ended, refused = {}, {}, []
    for number, text in whole:
        fields = plain_fields(text, 1)
        folder, _, name = fields[0].rpartition('/') if fields else ('', '', '')
        if text in skipped:
            if name.startswith('DONE-'):
                ended.setdefault(folder, set()).add(name[len('DONE-'):])
            continue
        marker, reason, owners = LISTED.fullmatch(name), None, []
        if not fields or not fields[0].startswith('/'):
            reason = 'bad-line'
        elif not closed_path(folder):
            reason = 'bad-path'
        else:
            owners = [user for user, roots in users.items() if root_below(roots, folder)]
            if len(owners) != 1:
                reason = 'unknown-user' if owners else 'outside-roots'  # it could be either's
            elif owners[0] not in with_row:
                reason = 'no-lane-row'
            elif not marker:
                reason = 'bad-tag'
        if reason:
            refused.append((number, reason, text))
        else:
            folders.setdefault((owners[0], folder), []).append((number, text) + marker.groups())
    found, counted = [], []
    for (user, folder), names in folders.items():
        texts = {}
        for entry in names:
            texts.setdefault(entry[1], []).append(entry)
        chosen = [entry for entry in names if entry[2] == 'DONE']
        tags = ended.get(folder, set()) | {entry[3] for entry in chosen}

        def rank(entry):
            """BLOCKED first, then the plain names: so the order of the list decides nothing."""
            return entry[2] != 'BLOCKED', not plain_name(*entry[2:]), entry[0]
        for entry in sorted((same[0] for same in texts.values() if same[0][2] != 'DONE'), key=rank):
            tag = listed_tag(*entry[2:])
            if tag not in tags:
                chosen += texts[entry[1]]
                if SEGMENT.fullmatch(tag):
                    tags.add(tag)
            elif not plain_name(*entry[2:]):
                counted.append(Counted(FROM_MIGRATION, entry[0], shown('-'.join(entry[2:]), 128), tag))
        for number, text, family, tag in chosen:
            tag = listed_tag(family, tag)
            if SEGMENT.fullmatch(tag):
                found.append(Line(user, folder, tag, FROM_MIGRATION, number))
            else:
                refused.append((number, 'bad-tag', text))
    found.sort(key=lambda line: line.number)
    return reading(FROM_MIGRATION, found, sorted(refused), unfinished, sorted(counted))


def read_source(config, source):
    """The Reading of the register, or of the migration list with the two files beside it."""
    if source == FROM_REGISTER:
        return parse_register(read_listed(config['register'], 'the register'), config['users'])
    listed, seen, rows = (read_listed(config[field], 'the file of %s' % field) for field in MIGRATION_FIELDS)
    return parse_markers(listed, seen, rows, config['users'])


def read_lines(config):
    """The Readings of the files that the config names: the register, then the migration list."""
    sources = (FROM_REGISTER, FROM_MIGRATION) if config['marker_list'] else (FROM_REGISTER,)
    return [read_source(config, source) for source in sources]


def merged(readings):
    """Every line once, in order. One that stands in both files names both as its source."""
    lines = {}
    for one in readings:
        for line in one.lines:
            known = lines.setdefault(line_id(line), line)
            if known is not line:
                lines[line_id(line)] = known._replace(source=known.source + '+' + line.source)
    return list(lines.values())


def watched_folders(users, line):
    """``(folders, too_deep)`` of a line: its own folder, then its task's ``out`` and ``work/out``.

    ``too_deep`` are those left out because they lie too far below the root. One that lies below no root of the user, as
    when the task folder itself is above the root, is not the line's to look into, and is in neither.
    """
    task = line.folder
    for tail in ('/work/out', '/out'):
        if task.endswith(tail):
            task = task[:-len(tail)]
            break
    folders, too_deep, roots = [line.folder], [], users[line.user]
    for folder in (task + '/out', task + '/work/out'):
        if folder in folders:
            continue
        if root_below(roots, folder):
            folders.append(folder)
        elif any(folder.startswith(root + '/') for root in roots):
            too_deep.append(folder)
    return folders, too_deep


def call_bytes(user, folders):
    """The size of the arguments of the call that lists ``folders`` as ``user``."""
    return sum(len(argument) + 1 for argument in [SUDO, '-n', '-u', user, '--', LIST_HELPER] + list(folders))


def admit(lines, config, active=()):
    """``(admitted, refused)`` under the caps. The caller leaves out the lines that were dropped.

    Those whose ID is in ``active`` are watched already and go first; then the order of the files counts. So a line that
    is new never drives out an older one.
    """
    limits, admitted, refused, folders = config['limits'], [], [], {}
    for line in sorted(lines, key=lambda one: line_id(one) not in active):  # a stable sort
        wanted = dict.fromkeys(folders.get(line.user, ()))
        wanted.update(dict.fromkeys(watched_folders(config['users'], line)[0]))
        reason = None
        if len(admitted) >= limits['lines']:
            reason = 'over-cap'
        elif len(wanted) > CALL_FOLDERS or call_bytes(line.user, wanted) > limits['arg_bytes']:
            reason = 'over-user-call'
        if reason:
            refused.append(refuse_line(line.source, line.number, reason, line_text(line).encode('ascii')))
        else:
            admitted.append(line)
            folders[line.user] = wanted
    return admitted, refused


def line_of(lines, name):
    """``(line, tag_match)``: which of the lines that watch one folder, oldest first, the marker ``name`` belongs to.

    It is the one with the longest tag that the name ends its prefix with, whole or up to a ``.`` or ``-``. If there is
    none, it is the newest line, and tag_match is False: the file may be another round's.
    """
    rest = name.partition('-')[2]
    fitting = [line for line in lines if rest == line.tag or rest.startswith((line.tag + '.', line.tag + '-'))]
    if not fitting:
        return lines[-1], False
    longest = max(len(line.tag) for line in fitting)
    return [line for line in fitting if len(line.tag) == longest][-1], True


def check_not_replaced(fd, config):
    """Refuse if the register's path no longer names the open file: what goes into that one, nobody will read."""
    mine = os.fstat(fd)
    try:
        there = os.stat(config['register'], follow_symlinks=False)
    except OSError:
        there = None
    if not there or not mine.st_nlink or (mine.st_dev, mine.st_ino) != (there.st_dev, there.st_ino):
        raise Refused('the register was replaced while the line was being added; list shows whether the line is there')


def add_line(config, user, folder, done):
    """Append one line to the register, for the marker name ``done``; its ID is returned."""
    if not DONE.fullmatch(done):
        raise Refused(LINE_REASONS['bad-tag'])
    line = Line(user, folder, done[len('DONE-'):], FROM_REGISTER, None)
    reason = line_reason(config['users'], user, folder, line.tag)
    if reason:
        raise Refused(LINE_REASONS[reason])
    data = (line_text(line) + '\n').encode('ascii')
    if len(data) > LINE_MAX_BYTES:
        raise Refused('the line would be longer than %d bytes' % LINE_MAX_BYTES)
    path = shown(config['register'], 512)
    fd = open_listed(config['register'], 'the register', os.O_RDWR | os.O_APPEND)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b'\n':
            raise Refused('the last line of the register has no newline: somebody is writing it, or left it so. '
                          'Nothing was added; look at the end of %s' % path)
        if size + len(data) > REGISTER_MAX_BYTES:
            raise Refused('the register would be larger than %d bytes' % REGISTER_MAX_BYTES)
        check_not_replaced(fd, config)
        written = os.write(fd, data)
        check_not_replaced(fd, config)
    except OSError as error:
        raise Refused('%s cannot be written (%s)' % (path, errno.errorcode.get(error.errno, '?')))
    finally:
        os.close(fd)
    if written != len(data):
        raise Refused('the line was written only in part; repair the end of %s' % path)
    return line_id(line)


def check_no_left_over(path):
    """Refuse register mode while v1's state file still holds watches: they would be ignored in silence."""
    try:
        document = read_json(path, 'the state file')
    except FileNotFoundError:
        return
    watches = document.get('watches') if isinstance(document, dict) else None
    if not isinstance(watches, list):
        raise Refused('the state file is not a donewatch state')
    if watches:
        raise Refused('%d watches of the mode without a register are left in the state file; let them end, or remove '
                      'them with the old config' % len(watches))


# ------------------------------------------------------------------------------------------------------ events

def whole(value, least=0):
    """Is it a whole number, and no boolean, of at least ``least``?"""
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def plain(value, limit):
    """Is it a string of at most ``limit`` printable ASCII characters?"""
    return isinstance(value, str) and len(value) <= limit and PLAIN.fullmatch(value) is not None


def fits(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def seconds_of(text):
    """The time that stamp() wrote as ``text``, or None."""
    match = STAMP.fullmatch(text) if isinstance(text, str) else None
    try:
        found = calendar.timegm(tuple(map(int, match.groups()))) if match else None
        return found if match and stamp(found) == text else None
    except (ValueError, OverflowError):
        return None


#: What an event must say in ``evidence`` for the replay to follow it; the lines are named by their IDs.
_COUNTS = {'line': lambda v: fits(LINE_ID, v), 'copies_register': whole, 'copies_migration_list': whole}
_MARKER = {'line': lambda v: fits(LINE_ID, v), 'state': lambda v: v in ('DONE', 'BLOCKED', 'QUESTION'),
           'change': lambda v: v in ('new', 'modified', 'present-at-start', 'removed'),
           'terminal': lambda v: isinstance(v, bool), 'tag_match': lambda v: isinstance(v, bool)}
NEEDED = dict([(kind, _MARKER) for kind in MARKER_KINDS] + [(kind, _COUNTS) for kind in DROP_KINDS])
EVENT_MEMBERS = {'v', 'at', 'source', 'kind', 'lane', 'task', 'path', 'key', 'evidence', 'cannot_check'}


def event_fault(event, path_limit=1024):
    """What keeps this object from being an event, as a few words, or None. Writer and reader both ask it."""
    if not isinstance(event, dict) or set(event) != EVENT_MEMBERS:
        return 'its members are not those of an event'
    source, kind, evidence, reasons = (event[name] for name in ('source', 'kind', 'evidence', 'cannot_check'))
    if not whole(event['v']) or event['v'] != EVENTS_VERSION or seconds_of(event['at']) is None:
        return 'its version or its time is not one'
    if not isinstance(source, str) or not isinstance(kind, str) or kind not in KINDS.get(source, ()):
        return 'its kind is not one of its source'
    if event['lane'] is not None and not fits(USER, event['lane']):
        return 'lane is neither null nor a plain user name'
    if event['task'] is not None and not fits(SEGMENT, event['task']):
        return 'task is neither null nor a tag'
    if event['path'] is not None and not (plain(event['path'], path_limit) and event['path'].startswith('/')):
        return 'path is neither null nor an absolute path of at most %d printable ASCII characters' % path_limit
    if not plain(event['key'], EVENT_MAX_BYTES):
        return 'its key is not plain text'
    if not isinstance(evidence, dict) or len(evidence) > 16 or not all(fits(MEMBER, name) for name in evidence):
        return 'evidence is not an object of at most 16 members with plain names'
    if not all(-2 ** 63 <= value < 2 ** 63 if isinstance(value, int) else plain(value, 200)
               for value in evidence.values()):
        return ('a value in evidence is no whole number of at most 64 bits, no boolean and no string of at most 200 '
                'printable ASCII characters')
    if not isinstance(reasons, list) or len(reasons) > 4 or \
            not all(isinstance(reason, str) and reason in CHECK_REASONS for reason in reasons):
        return 'cannot_check is not a list of at most 4 known reasons'
    if kind == 'CANNOT-CHECK' and not reasons:
        return 'cannot_check is empty, and must give the reason'
    if kind in NEEDED and event['path'] is None or \
            not all(name in evidence and good(evidence[name]) for name, good in NEEDED.get(kind, {}).items()):
        return 'its path or its evidence lacks what its kind needs'
    return None


def make_event(now, source, kind, key, lane=None, task=None, path=None, evidence=None, reasons=()):
    return {'v': EVENTS_VERSION, 'at': stamp(now), 'source': source, 'kind': kind, 'lane': lane, 'task': task,
            'path': path, 'key': key, 'evidence': evidence or {}, 'cannot_check': list(reasons)}


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))  # ASCII, and on one line


def event_line(event):
    """The one line of an event, or a refusal: nothing is written that the replay would not take."""
    fault = event_fault(event)
    if fault:
        raise Refused('the event is refused: %s' % fault)
    line = compact(event).encode('ascii') + b'\n'
    if len(line) > EVENT_MAX_BYTES:
        raise Refused('the event is refused: it would be longer than %d bytes' % EVENT_MAX_BYTES)
    return line


def read_event(raw):
    """The event of one line without its newline, or None: the line is damaged."""
    try:
        event = strict_json(raw, 'the event')
    except Refused:
        return None
    return None if event_fault(event) else event


def token_text(generation, offset):
    return '%s:%d' % (generation, offset)


def token_parts(token):
    generation, offset = TOKEN.fullmatch(token).groups()
    return generation, int(offset)


class Damage:
    """The damaged lines that a replay passed over: the first, and how many. There may be very many of them."""

    def __init__(self):
        self.clear()

    def clear(self):
        self.first, self.count = None, 0

    def __call__(self, token):
        self.first, self.count = self.first or token, self.count + 1

    def __bool__(self):
        return self.count > 0


class EventsFile:
    """One open events file: its generation, the one before it, where its header ends, and its size."""

    def __init__(self, fd, name):
        self.fd, self.name = fd, name
        self.size = os.fstat(fd).st_size
        head, newline, _ = os.pread(fd, 256, 0).partition(b'\n')
        self.begin = len(head) + 1
        try:
            header = strict_json(head, 'the header') if newline else None
        except Refused:
            header = None
        if not isinstance(header, dict) or set(header) != {'gen', 'kind', 'prev', 'v'} \
                or header['kind'] != 'EVENTS-START' or not whole(header['v']) or header['v'] != EVENTS_VERSION \
                or not fits(GENERATION, header['gen']) \
                or not (header['prev'] is None or fits(GENERATION, header['prev'])):
            raise Refused('%s does not begin with a header that this program knows; move it away' % name)
        self.generation, self.previous = header['gen'], header['prev']

    def repair(self):
        """Cut a torn last line off: its writer was stopped, and nobody was given it. The header's newline stays."""
        end = self.size
        while True:
            begin = max(0, end - PIECE)
            found = os.pread(self.fd, end - begin, begin).rfind(b'\n')
            if found >= 0:
                break
            end = begin
        whole_size = begin + found + 1
        if whole_size < self.size:
            os.ftruncate(self.fd, whole_size)
            os.fsync(self.fd)
            self.size = whole_size

    def starts_line(self, offset):
        return self.begin <= offset <= self.size and os.pread(self.fd, 1, offset - 1) == b'\n'

    def lines(self, offset):
        """``(raw, start, end)`` of each whole line from ``offset`` on, read in pieces.

        ``raw`` is None for a line longer than any event: it is not kept, only passed. What follows the last newline
        is a line in the making, or a torn one, and is not given.
        """
        start, rest, length = offset, b'', 0  # of the line that is being read
        while offset < self.size:
            piece = os.pread(self.fd, min(PIECE, self.size - offset), offset)
            if not piece:
                break
            offset += len(piece)
            *ended, last = piece.split(b'\n')
            for part in ended:
                length += len(part)
                end = start + length + 1
                yield (rest + part if length < EVENT_MAX_BYTES else None), start, end
                start, rest, length = end, b'', 0
            length += len(last)
            rest = rest + last if length < EVENT_MAX_BYTES else b''


class Journal:
    """The events files of one config folder. Only lock() may be called without the lock.

    Every writer (``run``, ``emit``, ``remove``) holds it exclusive and uses append(), the one function that adds to a
    file; a reader holds it shared. The order of the locks is fixed: run lock, v1's state lock, events lock, read lock.
    No code takes an earlier one while it holds a later one.
    """

    def __init__(self, home):
        self.home = home

    def path(self, name):
        return os.path.join(self.home, name)

    def lock(self, shared=False, blocking=True):
        return file_lock(self.path(EVENTS_LOCK_NAME), blocking, 'the events file is in use', shared)

    def exist(self):
        return any(os.path.lexists(self.path(name)) for name in (EVENTS_NAME, OLD_EVENTS_NAME))

    def replace(self, name, data):
        """Write a whole file beside the config: another program sees the old one or the new one, never a part."""
        temporary = self.path(name + '.tmp')
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)  # left by a writer that was stopped; whoever writes ``name`` holds its lock
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            try:
                if os.write(fd, data) != len(data):
                    raise OSError(errno.ENOSPC, 'a short write')
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, self.path(name))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        self.sync_folder()

    def sync_folder(self):
        """A rename lasts through a power failure only when its folder is written too."""
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def begin(self, previous):
        """Make the current file, with nothing in it but its header."""
        header = {'gen': secrets.token_hex(8), 'kind': 'EVENTS-START', 'prev': previous, 'v': EVENTS_VERSION}
        self.replace(EVENTS_NAME, compact(header).encode('ascii') + b'\n')

    @contextlib.contextmanager
    def files(self, writing=False):
        """The open events files, oldest first. The one before counts if the current header names it, or if it is alone.

        ``writing`` needs the exclusive lock. It makes the current file if there is none, as on the first day or after
        a stop between the two steps of start_new_file(), and cuts a torn last line off. So the last one is the current.
        """
        with contextlib.ExitStack() as held:
            def opened(name, what):
                try:
                    fd = open_private(self.path(name), os.O_RDWR | os.O_APPEND if writing else os.O_RDONLY, what,
                                      exact=True)
                except FileNotFoundError:
                    return None
                held.callback(os.close, fd)
                return EventsFile(fd, what)
            old = opened(OLD_EVENTS_NAME, 'the events file before this one')
            current = opened(EVENTS_NAME, 'the events file')
            if writing:
                if current is None:
                    self.begin(old and old.generation)
                    current = opened(EVENTS_NAME, 'the events file')
                current.repair()
            if old and current and current.previous != old.generation:
                old = None
            yield [one for one in (old, current) if one]

    @staticmethod
    def find(files, token):
        """The place of ``token`` as ``(which file, offset)``, or None if it is not at the start of a line of them."""
        generation, offset = token_parts(token)
        for place, one in enumerate(files):
            if one.generation == generation and one.starts_line(offset):
                return place, offset
        return None

    @staticmethod
    def replay(files, place, take, damaged):
        """Give each event from ``place`` on to ``take(event, token of its end)``, and return the token of the end.

        ``place`` is from find(), or None for the beginning of the oldest file. A whole line that is no event of ours
        does not stop the replay: ``damaged(token of its start)`` is called in its turn.
        """
        first, offset = place or (0, None)
        token = None
        for one in files[first:]:
            begin = one.begin if offset is None else offset
            offset, token = None, token_text(one.generation, begin)
            for raw, start, end in one.lines(begin):
                token = token_text(one.generation, end)
                event = None if raw is None else read_event(raw)
                if event is None:
                    damaged(token_text(one.generation, start))
                else:
                    take(event, token)
        return token

    @staticmethod
    def append(files, events):
        """Add the events to the current file, all or none, and return the token of the end of each.

        If the one write falls short, or it or the fsync fails, the file is cut back to its old size: no reader sees
        these bytes, for the lock is held until then.
        """
        current = files[-1]
        lines = [event_line(event) for event in events]
        data = b''.join(lines)
        if current.size + len(data) > EVENTS_STOP:
            raise EventsFull('the events file has reached %d MiB and nothing was written; read on with wait, so that a '
                             'new file can begin' % (EVENTS_STOP >> 20))
        if not data:
            return []
        try:
            if os.write(current.fd, data) != len(data):
                raise OSError(errno.ENOSPC, 'a short write')
            os.fsync(current.fd)
        except BaseException:
            os.ftruncate(current.fd, current.size)
            os.fsync(current.fd)
            raise
        ends = []
        for line in lines:
            current.size += len(line)
            ends.append(token_text(current.generation, current.size))
        return ends

    def read_record(self):
        """What was read, by ``wait``: ``(generation, offset)``, or None if nothing was, or if the record is damaged."""
        try:
            record = read_json(self.path(READ_NAME), 'the read record')
        except (FileNotFoundError, Refused):
            return None
        if not isinstance(record, dict) or set(record) != {'gen', 'offset', 'at'} or not whole(record['offset']) \
                or not fits(GENERATION, record['gen']):
            return None
        return record['gen'], record['offset']

    def may_start_new_file(self, files):
        """Is it shown that the file before this one was read to its end? If there is none, nothing can be lost.

        A token of the current file is given only by a ``wait`` that has printed all of the one before.
        """
        if not os.path.lexists(self.path(OLD_EVENTS_NAME)):
            return True
        record = self.read_record()
        return len(files) == 2 and record is not None and record[0] == files[-1].generation

    def start_new_file(self, files):
        """The current file becomes the one before, and a new one names it. After a stop between, files() goes on."""
        os.replace(self.path(EVENTS_NAME), self.path(OLD_EVENTS_NAME))
        self.sync_folder()
        self.begin(files[-1].generation)


def counts_of(readings):
    """``{ID: {source: how often the text of the line stands in that file}}`` of the Readings of read_lines()."""
    counts = {}
    for source, one in zip((FROM_REGISTER, FROM_MIGRATION), readings):
        for name, number in one.copies.items():
            counts.setdefault(name, {FROM_REGISTER: 0, FROM_MIGRATION: 0})[source] = number
    return counts


def higher(now, then):
    """Does a line stand in one of the files more often than when it was dropped? Then it was written again."""
    return any(now[source] > then[source] for source in now)


class Progress:
    """What ``run`` knows of each line: a checkpoint of the events files, true up to the token ``applied``.

    lines: {ID: {first_seen, newest, done, paths, baselines, listed}}, of which ``paths`` is {path: {key, token}},
        ``baselines`` {path: key} of what was there when its folder was first listed, and ``listed`` these folders
    dropped: {ID: {source: copies}}, how often the line's text stood in each file when it was dropped
    conditions: {key: the time of the last event with it}, for what is not a marker
    cursors, spools: for the passes; the events say nothing of them
    folders: {folder: {mtime, changed}}, of which ``changed`` is the time since when no marker followed a change
    budgets: {lane, or '' for none: {start, written, dropped}}: the hour of ``run``, of which ``dropped`` is {hash of
        the key: kind}. ``emit`` has its own in Memory.
    """
    FIELDS = ('applied', 'lines', 'dropped', 'conditions', 'cursors', 'spools', 'folders', 'budgets')

    def __init__(self):
        self.applied = None
        self.lines, self.dropped, self.conditions, self.cursors, self.spools = {}, {}, {}, {}, {}
        self.folders, self.budgets = {}, {}

    @classmethod
    def load(cls, journal):
        """The saved one, a new one if there is none, or a refusal if it is damaged."""
        progress = cls()
        try:
            document = read_json(journal.path(PROGRESS_NAME), 'the state file of register mode', PROGRESS_MAX_BYTES)
        except FileNotFoundError:
            return progress
        if not cls.good(document):
            raise Refused('the state file of register mode is damaged; move %s away, and it is made again from the '
                          'events files' % PROGRESS_NAME)
        for field in cls.FIELDS:
            setattr(progress, field, document[field])
        return progress

    @classmethod
    def good(cls, document):
        def token(value):
            return value is None or fits(TOKEN, value)

        def every(value, name, member):
            return isinstance(value, dict) and all(name(key) and member(one) for key, one in value.items())

        def members(value, **wanted):
            return isinstance(value, dict) and set(value) == set(wanted) and \
                all(good(value[name]) for name, good in wanted.items())

        def text(value):
            return plain(value, EVENT_MAX_BYTES)

        def newest(value):
            return value is None or members(value, state=text, change=text, terminal=lambda v: isinstance(v, bool),
                                            tag_match=lambda v: isinstance(v, bool), token=lambda v: fits(TOKEN, v))

        def line(value):
            return members(value, first_seen=whole, newest=newest, done=token,
                           paths=lambda v: every(v, text, lambda one: members(one, key=text,
                                                                              token=lambda t: fits(TOKEN, t))),
                           baselines=lambda v: every(v, text, text),
                           listed=lambda v: isinstance(v, list) and all(map(text, v)))
        return isinstance(document, dict) and set(document) == {'schema', *cls.FIELDS} \
            and whole(document['schema']) and document['schema'] == PROGRESS_SCHEMA and token(document['applied']) \
            and every(document['lines'], lambda name: fits(LINE_ID, name), line) \
            and every(document['dropped'], lambda name: fits(LINE_ID, name),
                      lambda one: isinstance(one, dict) and set(one) == {FROM_REGISTER, FROM_MIGRATION}
                      and all(map(whole, one.values()))) \
            and every(document['conditions'], text, whole) \
            and every(document['cursors'], lambda name: fits(USER, name), text) \
            and every(document['spools'], lambda name: fits(USER, name),
                      lambda one: members(one, gen=lambda v: fits(GENERATION, v), read=whole)) \
            and every(document['folders'], text, lambda one: members(
                one, mtime=whole, changed=lambda v: v is None or whole(v))) \
            and every(document['budgets'], lambda name: name == '' or fits(USER, name), lambda one: members(
                one, start=whole, written=whole, dropped=lambda v: every(v, text, text)))

    def data(self):
        document = dict({field: getattr(self, field) for field in self.FIELDS}, schema=PROGRESS_SCHEMA)
        return json.dumps(document, indent=1, sort_keys=True).encode('ascii') + b'\n'

    def save(self, journal):
        """The caller holds the run lock, and has written and synced every event that this speaks of."""
        data = self.data()
        if len(data) > PROGRESS_MAX_BYTES:
            raise Refused('the state of register mode would be larger than %d MiB' % (PROGRESS_MAX_BYTES >> 20))
        journal.replace(PROGRESS_NAME, data)

    def line(self, name, now):
        """The record of a line that is watched, made if it is new."""
        return self.lines.setdefault(name, {'first_seen': int(now), 'newest': None, 'done': None, 'paths': {},
                                            'baselines': {}, 'listed': []})

    def told_elsewhere(self, name, path, key):
        """The marker of an event that is recorded for another line of its folder. If that line goes, it is no news."""
        line = self.lines.get(name)
        if line:
            line['paths'].pop(path, None)  # it belonged to this one before the other line came
            line['baselines'][path] = 'other|' + key

    def drop(self, name, counts):
        self.lines.pop(name, None)
        self.dropped[name] = dict(counts)

    def settle(self, counts):
        """Compare the dropped lines with what counts_of() says now, and return the IDs that are open again.

        A higher count in either file opens a line again. A lower one means a trimmed file, and is the new measure.
        """
        opened = []
        for name, then in list(self.dropped.items()):
            now = counts.get(name)
            if now is None:
                del self.dropped[name]  # it stands nowhere: the next line with this text is a new one
            elif higher(now, then):
                del self.dropped[name]
                opened.append(name)
            else:
                self.dropped[name] = dict(now)
        return opened

    def apply(self, event, token, now):
        """Take in one event of the files. What the lane check reports is not this program's to follow."""
        kind, evidence, path = event['kind'], event['evidence'], event['path']
        if event['source'] == 'lane-check':
            return
        self.note(self.budgets, event)
        if kind in DROP_KINDS:
            self.drop(evidence['line'], {FROM_REGISTER: evidence['copies_register'],
                                         FROM_MIGRATION: evidence['copies_migration_list']})
        elif kind in MARKER_KINDS:
            self.dropped.pop(evidence['line'], None)  # record() writes none for a dropped line: it was opened again
            line = self.line(evidence['line'], now)
            if os.path.dirname(path) not in line['listed']:
                line['listed'].append(os.path.dirname(path))
            if evidence['change'] == 'removed':
                line['paths'].pop(path, None)
                line['baselines'].pop(path, None)  # if it comes back, even as the same file, it is new
                return
            line['paths'][path] = {'key': event['key'], 'token': token}
            if evidence['change'] == 'present-at-start':
                line['baselines'][path] = event['key']
            line['newest'] = dict({name: evidence[name] for name in ('state', 'change', 'terminal', 'tag_match')},
                                  token=token)
            if evidence['state'] == 'DONE' and evidence['tag_match']:
                line['done'] = token
        else:
            if kind == 'OUT-FOLDER-CHANGED' and whole(evidence.get('mtime_ns')):
                self.folders[path] = {'mtime': evidence['mtime_ns'], 'changed': None}
            self.conditions[event['key']] = seconds_of(event['at'])

    @staticmethod
    def note(budgets, event):
        """Count an event of ``run`` that is written, in ``budgets``. A lost state gets the hour back in this way."""
        kind, lane, at = event['kind'], event['lane'] or '', seconds_of(event['at'])
        if kind == 'RATE-LIMITED':
            evidence = event['evidence']
            if evidence.get('state') == 'end':
                budgets.pop(lane, None)
            elif lane in budgets:
                budgets[lane]['dropped'][str(evidence.get('dropped_key'))] = str(evidence.get('dropped_kind'))
        elif kind not in NEVER_DROPPED:
            if lane not in budgets or not Memory.recent(budgets[lane]['start'], at):
                budgets[lane] = {'start': at, 'written': 0, 'dropped': {}}
            budgets[lane]['written'] += 1

    def forget_unread(self, record):
        """The files that ``applied`` names are gone: forget every marker event that no ``wait`` had read.

        ``record`` is that of read_record(). If it is in the generation of ``applied``, which is the newest one known
        here, then all of the older ones was read. Of any other nothing is known, and that is not read.
        """
        newest = token_parts(self.applied)[0]

        def was_read(token):
            generation, offset = token_parts(token)
            if record is None:
                return False
            return offset <= record[1] if generation == record[0] else record[0] == newest
        for line in self.lines.values():
            line['paths'] = {path: one for path, one in line['paths'].items() if was_read(one['token'])}
            if line['newest'] and not was_read(line['newest']['token']):
                line['newest'] = None
            if line['done'] and not was_read(line['done']):
                line['done'] = None


class Ledger:
    """The events files and the state together, for ``run``: the caller holds the run lock.

    The files are the journal and the state is a checkpoint of them. So the order is always: append and sync the
    events, then save the state; and what others wrote meanwhile is taken in before ``applied`` moves past it.
    """

    def __init__(self, home, clock=time.time):
        self.journal, self.clock = Journal(home), clock
        self.progress = Progress.load(self.journal)
        #: What was wrong with the files and is in no event yet: the token that is no place in them, and damaged lines.
        self.replaced, self.damage = None, Damage()

    def event(self, kind, key, **more):
        return make_event(self.clock(), 'watcher', kind, key, **more)

    def catch_up(self):
        """At the start of ``run`` and of each pass: take in what is new in the files; start a new file if it is due."""
        before = self.progress.data()
        with self.journal.lock():
            with self.journal.files(writing=True) as files:
                found = self._take_in(files)
                due = files[-1].size >= EVENTS_ROTATE
                begun = due and self.journal.may_start_new_file(files)
                if begun:  # first, for a full file takes no event any more
                    self.journal.start_new_file(files)
                else:
                    self._write(files, found + (self._near_cap(files[-1]) if due else []))
            if begun:
                with self.journal.files(writing=True) as files:
                    self._write(files, found)
        if self.progress.data() != before:
            self.save()

    def _near_cap(self, current):
        key = compact(['watcher', 'EVENTS-NEAR-CAP', current.generation])
        if key in self.progress.conditions:
            return []
        return [self.event('EVENTS-NEAR-CAP', key,
                           evidence={'state': 'previous-file-not-read', 'size': current.size})]

    def record(self, events, silent=(), whose=None, others=None):
        """Append the events of a pass, then save the state. Returns the events that were written.

        A line that was removed by hand since the pass began gets no event of its own any more. ``silent`` is that of
        within_budgets(). ``whose`` and ``others`` are {(lane, key) of an event: IDs of lines}: those that it is of, if
        its evidence does not name its line, and those that a marker does not belong to though they watch its folder.
        """
        whose, others = whose or {}, others or {}
        with self.journal.lock():
            with self.journal.files(writing=True) as files:
                known = set(self.progress.dropped)
                found = self._take_in(files)
                gone = set(self.progress.dropped) - known

                def of_gone(event):
                    lines = [event['evidence'].get('line')] if event['kind'] in NEEDED else \
                        whose.get((event['lane'], event['key']))
                    return bool(lines) and gone.issuperset(lines)
                kept = [event for event in events if not of_gone(event)]
                self._write(files, found + kept)
        for event in kept:  # not before: the marker of an event that was not written is still to be told
            for name in others.get((event['lane'], event['key']), ()):
                self.progress.told_elsewhere(name, event['path'], event['key'])
        now, budgets = self.clock(), self.progress.budgets
        for lane, name, kind in silent:
            if lane in budgets:
                budgets[lane]['dropped'][name] = kind
        self.progress.budgets = {lane: one for lane, one in budgets.items()
                                 if one['dropped'] or Memory.recent(one['start'], now)}
        self.save()
        return kept

    def save(self):
        self.progress.save(self.journal)

    def _write(self, files, events):
        for event, token in zip(events, self.journal.append(files, events)):
            self._apply(event, token)
            self.progress.applied = token

    def _take_in(self, files):
        """Replay what lies behind ``applied``, and return the events that say what was wrong with it."""
        progress = self.progress
        place = progress.applied and self.journal.find(files, progress.applied)
        if progress.applied and not place:
            self.replaced = progress.applied
            progress.forget_unread(self.journal.read_record())
        progress.applied = self.journal.replay(files, place, self._apply, self.damage)
        wrong = []
        if self.replaced:
            wrong.append((['watcher', 'events-replaced', self.replaced],
                          {'state': 'files-replaced', 'applied': self.replaced}))
        if self.damage:  # one event for all of them, however many there are
            wrong.append((['watcher', 'events-damaged', self.damage.first],
                          {'state': 'damaged-line', 'first': self.damage.first, 'count': self.damage.count}))
        name = shown(self.journal.path(EVENTS_NAME), 512)
        return [self.event('CANNOT-CHECK', compact(key), path=name, evidence=evidence, reasons=['events-replaced'])
                for key, evidence in wrong]

    def _apply(self, event, token):
        """Take in an event. One that says what was wrong speaks of all that stands before it, so that is said."""
        state = event['evidence'].get('state') if event['kind'] == 'CANNOT-CHECK' else None
        if event['source'] == 'watcher' and state == 'damaged-line':
            self.damage.clear()  # the same object: a replay may be at work with it
        elif event['source'] == 'watcher' and state == 'files-replaced' and \
                event['evidence'].get('applied') == self.replaced:
            self.replaced = None
        self.progress.apply(event, token, self.clock())


# -------------------------------------------------------------------------------------------------------- emit

REPORT_MEMBERS = {'kind', 'lane', 'task', 'path', 'evidence', 'cannot_check'}
#: Never dropped by the hourly budget, and not counted in it.
UNLIMITED = ('LANE-MISSING',)


def read_report(raw, source, now):
    """The event of one JSON object that a caller of ``emit`` gives, or a refusal."""
    if len(raw) > REPORT_MAX_BYTES:
        raise Refused('the object is longer than %d bytes' % REPORT_MAX_BYTES)
    report = strict_json(raw, 'the object')
    if not isinstance(report, dict):
        raise Refused('that is not a JSON object')
    unknown, missing = sorted(set(report) - REPORT_MEMBERS), sorted(REPORT_MEMBERS - set(report))
    if unknown:
        raise Refused('the object has an unknown member: %s' % ', '.join(shown(name) for name in unknown[:3]))
    if missing:
        raise Refused('the object lacks a member: %s' % ', '.join(missing))
    kind, evidence = report['kind'], report['evidence']
    if not isinstance(kind, str) or kind not in KINDS[source] or kind == 'RATE-LIMITED':
        raise Refused('kind is not one that %s reports' % source)
    if not isinstance(evidence, dict):
        raise Refused('evidence is not an object')
    # It ends every open condition of its lane. For one good session of several, each check would write them all again.
    if kind == 'LANE-OK' and (report['lane'] is None or 'session' in evidence or 'subkey' in evidence):
        raise Refused('LANE-OK speaks for all sessions of one lane user: name the lane, and no session or subkey')
    # The values first, the key after them: what the parser takes may be nested too deeply to be written again.
    event = dict(report, v=EVENTS_VERSION, at=stamp(now), source=source, key='')
    fault = event_fault(event, path_limit=512)
    if fault:
        raise Refused(fault)
    parts = [report['lane'], report['path'], evidence.get('session'), evidence.get('subkey')]
    event['key'] = compact([source, kind] + ['' if part is None else part for part in parts])
    event_line(event)  # it refuses one that is too long
    return event


class Memory:
    """What ``emit`` wrote in the last hour, true up to the token ``applied``. The events files hold it too.

    keys: {lane, or '' for none: {'open': {hash of the key: its last time}, 'ok': the same}}. ``ok`` is for LANE-OK and
    ``open`` for every other kind. The lane must stand there, for LANE-OK ends the open conditions of one lane.
    budgets: {lane, or '' for none: {start, written, dropped}}, of which ``dropped`` is {kind: how many}
    """

    def __init__(self):
        self.applied, self.keys, self.budgets = None, {}, {}

    @classmethod
    def load(cls, journal):
        """The saved one, or an empty one if there is none that can be used: then it is made from the files again."""
        memory = cls()
        try:
            document = read_json(journal.path(MEMORY_NAME), 'the memory of emit')
        except (FileNotFoundError, Refused):
            return memory
        if cls.good(document):
            memory.applied, memory.keys, memory.budgets = (document[name] for name in ('applied', 'keys', 'budgets'))
        return memory

    @staticmethod
    def good(document):
        def lane(value):
            return value == '' or fits(USER, value)

        def keys(value):
            return isinstance(value, dict) and set(value) == {'open', 'ok'} and all(
                isinstance(some, dict) and all(map(whole, some.values())) for some in value.values())

        def budget(value):
            return isinstance(value, dict) and set(value) == {'start', 'written', 'dropped'} \
                and whole(value['start']) and whole(value['written']) and isinstance(value['dropped'], dict) \
                and all(kind in KINDS['lane-check'] and whole(count, 1) for kind, count in value['dropped'].items())
        return isinstance(document, dict) and set(document) == {'v', 'applied', 'keys', 'budgets'} \
            and whole(document['v']) and document['v'] == EVENTS_VERSION and fits(TOKEN, document['applied']) \
            and isinstance(document['keys'], dict) \
            and all(lane(name) and keys(some) for name, some in document['keys'].items()) \
            and isinstance(document['budgets'], dict) \
            and all(lane(name) and budget(one) for name, one in document['budgets'].items())

    def data(self):
        return compact({'v': EVENTS_VERSION, 'applied': self.applied, 'keys': self.keys,
                        'budgets': self.budgets}).encode('ascii') + b'\n'

    @staticmethod
    def hash(event):
        return hashlib.sha256(event['key'].encode('ascii')).hexdigest()[:32]

    @staticmethod
    def recent(then, now):
        """Within the last hour. A time that lies ahead, since the clock was set back, is not."""
        return 0 <= now - then < HOUR

    def catch_up(self, journal, files, now):
        """Take in what the files hold behind ``applied``: all of it, if that is no place in them."""
        place = self.applied and journal.find(files, self.applied)
        if not place:
            self.keys, self.budgets = {}, {}
        damage, taken = Damage(), itertools.count(1)

        def damaged(token):
            damage(token)
            self.keys.clear()  # it may have been a LANE-OK: a report too many is better than one too few

        def take(event, _):
            self.note(event)
            if next(taken) % (4 * KEYS_MAX) == 0:  # so that a long replay holds no more than that and the bound
                self.prune_keys(now)
        self.applied = journal.replay(files, place, take, damaged)
        self.prune_keys(now)
        self.budgets = {lane: one for lane, one in self.budgets.items()
                        if one['dropped'] or self.recent(one['start'], now)}
        return damage

    def prune_keys(self, now):
        """Keep the keys of the last hour, and of these the newest."""
        kept = [(at, lane, which, name) for lane, both in self.keys.items() for which, some in both.items()
                for name, at in some.items() if self.recent(at, now)]
        self.keys = {}
        for at, lane, which, name in sorted(kept)[-KEYS_MAX:]:
            self.keys.setdefault(lane, {'open': {}, 'ok': {}})[which][name] = at

    def note(self, event):
        """Take in one event that stands in the file."""
        if event['source'] != 'lane-check':
            return
        kind, lane, at = event['kind'], event['lane'] or '', seconds_of(event['at'])
        if kind == 'RATE-LIMITED':
            if event['evidence'].get('state') == 'end':
                self.budgets.pop(lane, None)
            elif lane in self.budgets:
                self.drop(lane, event['evidence'].get('dropped_kind'))
            return
        # LANE-OK ends every condition of its lane, and a condition ends its LANE-OK: each is news after the other.
        this, other = ('ok', 'open') if kind == 'LANE-OK' else ('open', 'ok')
        known = self.keys.setdefault(lane, {'open': {}, 'ok': {}})
        known[this][self.hash(event)] = at
        known[other] = {}
        if kind in UNLIMITED:
            return
        budget = self.budgets.get(lane)
        if budget is None or not self.recent(budget['start'], at):
            budget = self.budgets[lane] = {'start': at, 'written': 0, 'dropped': {}}
        budget['written'] += 1

    def drop(self, lane, kind):
        if kind in KINDS['lane-check']:
            dropped = self.budgets[lane]['dropped']
            dropped[kind] = dropped.get(kind, 0) + 1

    def judge(self, event, now):
        """``(word, events to write)`` for a report. A drop that writes nothing is counted here, others by note()."""
        kind, lane = event['kind'], event['lane'] or ''
        known, budget = self.keys.get(lane, {}).get('ok' if kind == 'LANE-OK' else 'open', {}), self.budgets.get(lane)
        if self.recent(known.get(self.hash(event), -HOUR), now):
            return 'unchanged', []
        before = []
        if budget and not self.recent(budget['start'], now):
            if budget['dropped']:
                counts = {'dropped_' + name.lower().replace('-', '_'): count
                          for name, count in budget['dropped'].items()}
                before = [self.limited(event, now, budget, dict(counts, state='end', written=budget['written'],
                                                                dropped=sum(budget['dropped'].values())))]
        elif budget and budget['written'] >= BUDGET and kind not in UNLIMITED:
            if not budget['dropped']:
                return 'rate-limited', [self.limited(event, now, budget, {'state': 'begin', 'limit': BUDGET,
                                                                          'dropped_kind': kind})]
            self.drop(lane, kind)
            return 'rate-limited', []
        return 'written', before + [event]

    @staticmethod
    def limited(event, now, budget, evidence):
        key = compact([event['source'], 'RATE-LIMITED', event['lane'] or '', evidence['state'], budget['start']])
        return make_event(now, event['source'], 'RATE-LIMITED', key, event['lane'], evidence=evidence)


def emit(home, clock, event):
    """Write one report, unless it is a repeat or over the budget: ``(word, damaged lines, memory saved)``."""
    journal = Journal(home)
    with journal.lock():
        with journal.files(writing=True) as files:
            memory = Memory.load(journal)
            before, now = memory.data(), int(clock())
            event = dict(event, at=stamp(now))  # it may have waited for the lock
            damage = memory.catch_up(journal, files, now)
            word, events = memory.judge(event, now)
            for one, token in zip(events, journal.append(files, events)):
                memory.note(one)
                memory.applied = token
            memory.prune_keys(now)
            saved = True
            if memory.data() != before:
                try:
                    journal.replace(MEMORY_NAME, memory.data())
                except OSError:
                    saved = False  # the event stands in the file, and the next emit reads it there
    return word, damage, saved


# ------------------------------------------------------------------------------------------------------ remove

def dropped_lines(journal, files, now):
    """``({ID: copies}, damaged lines)`` of the lines that are dropped, by the saved state and the events after it."""
    progress, damage = Progress.load(journal), Damage()
    place = progress.applied and journal.find(files, progress.applied)
    journal.replay(files, place, lambda event, token: progress.apply(event, token, now), damage)
    return progress.dropped, damage


def remove_line(config, home, clock, name):
    """Drop one line by an event, which ``run`` applies: the state is ``run``'s alone. Returns the Damage."""
    journal, unknown = Journal(home), 'no line that is watched has that id'
    if name not in counts_of(read_lines(config)):
        raise Refused(unknown)  # before any file is made, the lock's too
    with journal.lock():
        readings = read_lines(config)
        counts = counts_of(readings).get(name)
        with journal.files() as files:  # so a refusal changes nothing in them
            now = clock()
            dropped, damage = dropped_lines(journal, files, now)
        if counts is None or (name in dropped and not higher(counts, dropped[name])):
            raise Refused(unknown)
        with journal.files(writing=True) as files:
            line = next(one for one in merged(readings) if line_id(one) == name)
            # A copy that is appended from now on is one more than this, so it opens the line again.
            evidence = {'line': name, 'copies_register': counts[FROM_REGISTER],
                        'copies_migration_list': counts[FROM_MIGRATION]}
            key = compact(['watcher', 'WATCH-REMOVED', name, counts[FROM_REGISTER], counts[FROM_MIGRATION]])
            journal.append(files, [make_event(now, 'watcher', 'WATCH-REMOVED', key, line.user, line.tag, line.folder,
                                              evidence)])
    return damage


# ---------------------------------------------------------------------------------------------------- calls

class Call:
    def __init__(self, user, argv, roots):
        self.user, self.argv, self.roots = user, argv, roots


class Interrupted(KeyboardInterrupt):
    """An interrupt is pending, so the wait ends. The signal's own handler runs later, when it is let through."""


class MaskLost(BaseException):
    """The signals could not be let through again, not at the second attempt either. The program must end.

    If it went on, no interrupt would ever stop it, and each program it started would be born with them blocked. So this
    is no Exception: what counts an error and goes on does not catch it.
    """


def interrupts():
    return signal.SIGINT, signal.SIGTERM, signal.SIGHUP


def set_mask(how, signals):
    """The signals that were blocked before. Where they cannot be blocked, nothing may be started: NotLaunched."""
    try:
        return signal.pthread_sigmask(how, signals)
    except (AttributeError, ValueError, OSError):
        raise NotLaunched('the signals cannot be held back')


def check_alone():
    """Raise NotLaunched if this process has another thread: the mask would then hold nothing back.

    It is the calling thread's own. The system gives a signal to any thread that does not block it, and Python then runs
    the handler in the main one, masked or not. Only a thread can start a thread, so one that is alone stays alone until
    it starts one itself.
    """
    try:
        count = len(os.listdir(THREADS))
    except OSError:
        count = threading.active_count()  # it does not know those that a C library started
    if count > 1:
        raise NotLaunched('this process has more than one thread, so the signals cannot be held back')


def block():
    """Block what may stop this program at any line; what was blocked before is returned, for unblock().

    A signal that comes from now on waits, and its handler runs inside unblock(). One that came just before is raised
    here, and then nothing is blocked that was not blocked before.
    """
    before = set_mask(signal.SIG_BLOCK, ())
    try:
        set_mask(signal.SIG_BLOCK, interrupts())
    except BaseException as error:
        try:
            unblock(before)
        except (NotLaunched, MaskLost):
            if isinstance(error, Exception):
                raise
        raise  # an interrupt that was delivered here: it ends the program, whatever became of the mask
    return before


def unblock(before):
    """Block ``before`` and nothing else. A failure is raised, but only after a second attempt: if that fails too, it is
    MaskLost. The next block() would take the signals that stayed blocked for the caller's own mask.
    """
    try:
        set_mask(signal.SIG_SETMASK, before)
    except NotLaunched:
        try:
            set_mask(signal.SIG_SETMASK, before)
        except NotLaunched:
            raise MaskLost('the signals cannot be let through again')
        raise


def stop_if_interrupted(before):
    """Raise Interrupted if a signal is pending that unblock(before) will deliver.

    One that the caller had blocked stays blocked, and one that is ignored (as under nohup) does nothing when it is let
    through, though the system keeps it pending until then. Neither ends a wait.
    """
    pending = signal.sigpending()
    if any(n in pending and n not in before and signal.getsignal(n) != signal.SIG_IGN for n in interrupts()):
        raise Interrupted


def weight(error):
    """Of two errors guarded() raises the one that weighs more, and of two that weigh the same the first.

    An interrupt that was delivered goes before all others. One that is only announced is not delivered any more once
    the mask is lost, so MaskLost goes before it.
    """
    if isinstance(error, Exception):
        return 0
    return 1 if isinstance(error, Interrupted) else 2 if isinstance(error, MaskLost) else 3


def guarded(enter, body, *cleanup, alone=True, needed=True):
    """``enter()``, then what ``body(before)`` returns; every step of ``cleanup`` is done, whatever the others do.

    All of it is masked, from before enter() until the last step is done. So no interrupt, not the second or third one
    either, can come between a result and its cleanup: it waits, and is delivered in the end. A body that waits must
    call stop_if_interrupted(before) meanwhile. No body lifts the mask: one that did could not be sure to get it back.

    ``alone``: another thread is as bad as a mask that cannot be set. If the mask is not ``needed``, all is done without
    it where it cannot be had, and ``before`` is None.

    One error is raised in the end: weight() says which.
    """
    try:
        if alone:
            check_alone()
        before = block()
    except NotLaunched:
        if needed:
            raise
        before = None
    result = failure = None
    try:
        enter()
        result = body(before)
    except BaseException as error:
        failure = error
    # block() again, to be sure of it. If that fails, the mask is not to be relied on: that is an error.
    for step in cleanup if before is None else (block,) + cleanup + (lambda: unblock(before),):
        try:
            step()
        except BaseException as error:
            if failure is None or weight(error) > weight(failure):
                failure = error
    if failure is None:
        return result
    try:
        raise failure
    finally:
        failure = None  # or it would refer to itself through this frame, and keep all it saw open until a collection


def set_sigchld(how):
    try:
        signal.signal(signal.SIGCHLD, how)
    except ValueError:  # not the main thread, which the program never is
        raise NotLaunched('SIGCHLD cannot be changed')


def sigchld_ignored():
    """Whether the system reaps children itself, so that their exit status is lost: subprocess then reports 0.

    A program is born with that if whoever started it ignored the signal. It must be set to its default while a child's
    status matters.
    """
    return signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN


def launch(argv, before=None, record=None):
    """The one place where this program starts another. stdout is a pipe; stderr is never collected.

    ``before`` is the mask that the program is born with, for the one that is held here must not be passed on to it;
    None if none is held. The new process does the rest itself, still masked and before it becomes the program: it calls
    ``record()``, if that is given, and gives up its handlers, which are this program's. Whatever breaks in it arrives
    here as subprocess.SubprocessError, without its number, and the program is not started.

    It holds copies of this program's descriptors until it becomes the program, and none after that: Popen closes them.
    So a lock that is held here is not kept by a program that is left over.

    ``record`` without ``before`` is a ValueError: with no mask to be born with, the new process has no step of its own.
    """
    if record and before is None:
        raise ValueError('a call is recorded only where the signals are held back')

    def prepare():
        if record:
            record()
        for number in interrupts():
            if callable(signal.getsignal(number)):  # or one that comes now would run in the copy of this program
                signal.signal(number, signal.SIG_DFL)
        unblock(before)
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=dict(ENV), preexec_fn=None if before is None else prepare)


class Runner:
    """Runs one call: ``(exit code, stdout)``, or None when it ran out of time or printed more than OUTPUT_LIMIT.

    stdout is bounded WHILE it is read; stderr is never collected. sudo runs as root, so the kill may be refused: then
    the wait ends anyway, the output is discarded, and the same user gets no new call (NotLaunched) until the old one
    has gone. Only this object remembers that: another process, or this program restarted, does not know of it.
    """

    def __init__(self):
        self.left = {}  # each program, from its start until it is known to have gone

    def __call__(self, argv, timeout):
        begun, started = [], []  # whether a program may have been started, and the one that was
        try:
            return self.run(argv, timeout, begun, started)
        except Exception as error:
            if begun and (started or not isinstance(error, NotLaunched)):
                raise Unsure(diagnosis(error))  # as for Child: whatever broke, the answer does not count
            raise error if isinstance(error, NotLaunched) else NotLaunched(diagnosis(error))

    def run(self, argv, timeout, begun, started):
        key = tuple(argv[:argv.index('--')])
        # If the poll fails, the program stays in ``left``: nobody knows that it has gone.
        if key in self.left and self.left[key].poll() is None:
            raise NotLaunched
        self.left.pop(key, None)
        deadline = time.monotonic() + timeout
        ignored = sigchld_ignored()

        def start():
            if ignored:
                set_sigchld(signal.SIG_DFL)

        def call(before):
            def check():
                stop_if_interrupted(before)
            begun.append(True)
            process = self.left[key] = self.launch(argv, before)
            started.append(process)
            return self.answer(process, deadline, None if before is None else check)

        def kill():
            for process in started:
                if process.returncode is None:
                    with contextlib.suppress(OSError):  # as with sudo, which is root's
                        process.kill()

        def close():
            for process in started:
                process.stdout.close()

        def bury():
            for process in started:
                self.wait(process, KILL_WAIT)
                if process.returncode is not None:
                    del self.left[key]

        def restore():
            if ignored:
                set_sigchld(signal.SIG_IGN)
        # An ignored SIGCHLD must be changed for the time of the call, which needs the mask. Otherwise the call is made
        # without the mask where it cannot be had: an interrupt can then leave the program behind.
        return guarded(start, call, kill, close, bury, restore, needed=ignored)

    @staticmethod
    def launch(argv, before):
        """The program, born with the mask ``before``: the one that is held here must not be passed on to it."""
        try:
            return launch(argv, before)
        except OSError as error:
            raise NotLaunched(diagnosis(error))

    def answer(self, process, deadline, check):
        output = self.collect(process.stdout, deadline, check)
        code = None if output is None else self.wait(process, deadline - time.monotonic(), check)
        return None if code is None else (code, output)

    @staticmethod
    def wait(process, seconds, check=None):
        """The program's exit code, or None if it still runs. ``check()`` is called at least every POLL seconds."""
        deadline = time.monotonic() + seconds
        while True:
            if check:
                check()
            remaining = max(0, deadline - time.monotonic())
            try:
                return process.wait(min(remaining, POLL))
            except subprocess.TimeoutExpired:
                if remaining <= POLL:
                    return None

    @staticmethod
    def collect(stream, deadline, check=None):
        """All that comes until the end of ``stream``, or None. ``check()`` is called at least every POLL seconds."""
        chunks, size = [], 0
        # Not DefaultSelector: that one is a descriptor of its own (epoll), and a lane user's call may have to wait
        # unmasked. An interrupt before ``with`` holds it, or as it lets go, would leave it open until some garbage
        # collection.
        with selectors.PollSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            while True:
                if check:
                    check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                if not selector.select(min(remaining, POLL) if check else remaining):
                    continue
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    return b''.join(chunks)
                size += len(chunk)
                if size > OUTPUT_LIMIT:
                    return None
                chunks.append(chunk)


# ------------------------------------------------------------------------------------- the calls of register mode

#: What the process that is to become sudo reads of itself, and a new ``run`` of a process that it finds recorded.
PROC, BOOT_ID = '/proc', '/proc/sys/kernel/random/boot_id'
CALL_NAME = 'donewatch.call.%s.json'
PID_MAX = 2 ** 31 - 1
#: Calls at once; seconds for all calls of a pass; and how many of these must remain for one more to be started. The
#: helper ends itself within 10.
CALLS_AT_ONCE, CALLS_SECONDS, CALL_NEEDS = 8, 50, 11
#: How soon a program that has closed its output is asked again whether it has ended; it doubles up to POLL.
FIRST_PAUSE = 0.001


def process_state(pid):
    """``(state letter, start time)`` of a process from /proc. An OSError or a ValueError if that cannot be read."""
    with open('%s/%s/stat' % (PROC, pid), 'rb') as handle:
        _, bracket, rest = handle.read(4096).rpartition(b')')  # the name before it may hold spaces and brackets
    fields = rest.split()
    if not bracket or len(fields) < 20:
        raise ValueError('that is no line of a process')
    return fields[0].decode('latin-1'), int(fields[19])


def boot_id():
    with open(BOOT_ID, encoding='ascii') as handle:
        return handle.read(64).strip()


class CallRecords:
    """One small file for each lane user whose call was started and is not known to have ended.

    The new process writes it itself, before it becomes sudo; its number and its start time stay the same then. So a
    watcher that is stopped at any moment, and started again, still knows of the call.
    """

    def __init__(self, home):
        self.journal = Journal(home)

    def path(self, user):
        return self.journal.path(CALL_NAME % user)

    def write(self, user):
        """For the calling process. It still holds a copy of the run lock, so no new ``run`` can begin before this."""
        record = {'pid': os.getpid(), 'start': process_state('self')[1], 'boot': boot_id(), 'at': int(time.time())}
        self.journal.replace(CALL_NAME % user, compact(record).encode('ascii') + b'\n')

    def remove(self, user):
        with contextlib.suppress(OSError):  # one that stays names a process that has gone, and is seen to be that
            os.unlink(self.path(user))

    def outstanding(self, user):
        """None if no recorded call of ``user`` still runs; then no record is left. Otherwise ``{'pid': number}``, or
        ``{}`` if the record does not say. Whatever cannot be told counts as running.
        """
        try:
            record = read_json(self.path(user), 'the record of a call', 4096)
        except FileNotFoundError:
            return None
        except (Refused, OSError):
            return {}
        if not isinstance(record, dict) or set(record) != {'pid', 'start', 'boot', 'at'} \
                or not whole(record['pid'], 1) or record['pid'] > PID_MAX or not whole(record['start']) \
                or not whole(record['at']) or record['boot'] == '' \
                or not plain(record['boot'], 64):
            return {}
        if self.runs(record):
            return {'pid': record['pid']}
        self.remove(user)
        return None

    @staticmethod
    def runs(record):
        with contextlib.suppress(OSError, ValueError):
            if boot_id() != record['boot']:
                return False
        try:
            os.kill(record['pid'], 0)  # it sends nothing
        except ProcessLookupError:
            return False
        except OSError:
            pass  # it is there, and another user's
        try:
            state, start = process_state(record['pid'])
        except (OSError, ValueError):
            return True  # as with a /proc that hides the processes of others
        return start == record['start'] and state not in 'ZX'


class Program:
    """A started program, as Batch uses it. The tests of the caps give one that only pretends to run."""

    def __init__(self, process):
        self.process, self.stream = process, process.stdout

    def begin(self):
        os.set_blocking(self.stream.fileno(), False)

    def read(self):
        """What is there, at most 64 KiB; b'' at the end of the output; None if there is nothing now."""
        try:
            return os.read(self.stream.fileno(), 65536)
        except BlockingIOError:
            return None

    def close(self):
        stream, self.stream = self.stream, None  # forgotten first: a close that fails has freed the number all the same
        if stream is not None:
            stream.close()

    def poll(self):
        return self.process.poll()

    def kill(self):
        with contextlib.suppress(OSError):  # as with sudo, which is root's
            self.process.kill()


def launch_program(argv, before, record):
    return Program(launch(argv, before, record))


def readable(programs, seconds):
    """Those of ``programs`` that have output, or have closed it, after a wait of at most ``seconds``."""
    if not programs:
        time.sleep(seconds)
        return []
    with selectors.PollSelector() as selector:
        for one in programs:
            selector.register(one.stream, selectors.EVENT_READ, one)
        return [key.data for key, _ in selector.select(seconds)]


#: What became of one call: ``reason`` is None if the program ended by itself in time, with its exit code and output.
#: Otherwise there is no evidence. ``path`` and ``evidence`` are for the event that says so, ``text`` for the log.
Answer = collections.namedtuple('Answer', 'reason code output path evidence text')


def no_answer(reason, path=None, text='', **evidence):
    return Answer(reason, None, None, path, evidence, text)


def errno_name(error):
    return errno.errorcode.get(getattr(error, 'errno', None), 'unknown')


class Slot:
    """One call: its program, its time limit, and what it has said so far."""

    def __init__(self, user, program, deadline):
        self.user, self.program, self.deadline = user, program, deadline
        self.chunks, self.size, self.ended, self.pause = [], 0, False, FIRST_PAUSE


class Batch:
    """Runs one call for each lane user, at most CALLS_AT_ONCE together: ``{user: Answer}``. One object for all passes.

    It runs once per pass under guarded(), so every start, read and end is masked, and an interrupt throws all of the
    answers away. No other program is started meanwhile, and no lock but the run lock may be held by the caller. There
    are no threads.

    What goes wrong with one call is no evidence for its lane and does nothing to the others. A program that cannot be
    ended is outstanding: its user gets no new call until it has gone, in this process by ``left`` and in the next one
    by its record.
    """

    def __init__(self, home, launch=launch_program, ready=readable, monotonic=time.monotonic):
        self.records = CallRecords(home)
        self.launch, self.ready, self.monotonic = launch, ready, monotonic
        self.left = {}  # each program, from its start until it is known to have gone
        self.alone = False  # as for Child: main() sets it

    def __call__(self, jobs, seconds=CALLS_SECONDS):
        """``jobs`` is {user: argument list}, in the order in which they are to start."""
        answers, slots, ignored = {}, [], sigchld_ignored()

        def start():
            if ignored:
                set_sigchld(signal.SIG_DFL)

        def each(action, chosen=lambda slot: True):
            """Do it for every slot. An error of one is no evidence for its lane; what is no Exception goes on up."""
            failure = None
            for slot in slots:
                try:
                    if chosen(slot):
                        action(slot)
                except Exception as error:
                    answers[slot.user] = no_answer('io-error', None, diagnosis(error), errno=errno_name(error))
                except BaseException as error:
                    if failure is None or weight(error) > weight(failure):
                        failure = error
            if failure is not None:
                raise failure

        def runs(slot):
            return self.left.get(slot.user) is slot.program

        def bury():
            """Wait for the end of each. One that cannot be asked takes nothing from the wait for the others."""
            deadline, pause = self.monotonic() + KILL_WAIT, FIRST_PAUSE  # for all of them together
            broken = None
            while True:
                try:
                    each(self.bury, runs)
                except BaseException as error:
                    if broken is None or weight(error) > weight(broken):
                        broken = error
                remaining = deadline - self.monotonic()
                if remaining <= 0 or not any(map(runs, slots)):
                    break
                self.ready([], min(pause, remaining))
                pause = min(pause * 2, POLL)
            if broken is not None:
                raise broken

        def restore():
            if ignored:
                set_sigchld(signal.SIG_IGN)
        try:
            guarded(start, lambda before: self.run(jobs, seconds, before, slots, answers),
                    lambda: each(lambda slot: slot.program.kill(), runs),
                    lambda: each(lambda slot: slot.program.close()), bury, restore, alone=self.alone)
        except Exception as error:  # the signals cannot be held back, or something of the batch itself broke
            return {user: no_answer('route-failed', None, diagnosis(error)) for user in jobs}
        return {user: answers[user] for user in jobs}

    def bury(self, slot):
        """Is it gone? Then its record goes too. It is known to be gone only when its end was seen."""
        if slot.program.poll() is not None:
            del self.left[slot.user]
            self.records.remove(slot.user)

    def outstanding(self, user):
        """As CallRecords.outstanding(), but a program of this process is asked itself."""
        program = self.left.get(user)
        if program is not None:
            if program.poll() is None:
                return self.records.outstanding(user) or {}
            del self.left[user]
            self.records.remove(user)
        return self.records.outstanding(user)

    def run(self, jobs, seconds, before, slots, answers):
        end, waiting, running = self.monotonic() + seconds, collections.deque(jobs.items()), []
        for user in list(self.left):
            with contextlib.suppress(Exception):  # one that cannot be asked is still running
                self.outstanding(user)  # also those that get no call in this pass
        while waiting or running:
            while waiting and len(running) < CALLS_AT_ONCE:
                stop_if_interrupted(before)
                user, argv = waiting.popleft()
                if end - self.monotonic() < CALL_NEEDS:
                    answers[user] = no_answer('pass-deadline')
                    continue
                slot = self.start(user, argv, end, before, slots, answers)
                if slot:
                    running.append(slot)
            stop_if_interrupted(before)
            if running:
                self.round(running, answers)
                running = [slot for slot in running if slot.user not in answers]

    def start(self, user, argv, end, before, slots, answers):
        """The Slot of the call, or None: then its answer says why there is none."""
        path = shown(self.records.path(user), 512)
        try:
            found = self.outstanding(user)
            if found is not None:
                answers[user] = no_answer('call-outstanding', path, **found)
                return None
            program = self.launch(argv, before, lambda: self.records.write(user))
        except subprocess.SubprocessError as error:  # from before it became sudo: the number of the error is lost
            answers[user] = no_answer('io-error', path, diagnosis(error))
        except Exception as error:
            answers[user] = no_answer('route-failed', None, diagnosis(error), errno=errno_name(error))
        else:
            self.left[user] = program
            slot = Slot(user, program, min(self.monotonic() + CALL_TIMEOUT, end))
            slots.append(slot)
            try:
                program.begin()
                return slot
            except Exception as error:
                answers[user] = no_answer('io-error', None, diagnosis(error), errno=errno_name(error))
            self.stop(program)
            return None
        with contextlib.suppress(Exception):
            self.records.outstanding(user)  # the program has gone, so this removes its record
        return None

    @staticmethod
    def stop(program):
        """End one program at once, whose answer does not count already. bury() sees its end."""
        for step in (program.kill, program.close):
            with contextlib.suppress(Exception):
                step()

    def round(self, running, answers):
        """One wait, then at most one read of each program, so that one that floods does not hold up the others."""
        now = self.monotonic()
        wait = min([POLL] + [slot.deadline - now for slot in running] + [slot.pause for slot in running if slot.ended])
        ready = self.ready([slot.program for slot in running if not slot.ended], max(0, wait))
        for slot in running:
            try:
                if slot.program in ready:
                    self.read(slot, answers)
                if slot.ended and slot.user not in answers:
                    self.finish(slot, answers)
                if slot.user not in answers and self.monotonic() >= slot.deadline:
                    answers[slot.user] = no_answer('call-timeout')
            except Exception as error:
                answers[slot.user] = no_answer('io-error', None, diagnosis(error), errno=errno_name(error))
            if slot.user in answers and slot.user in self.left:  # it ends alone, and the others go on
                self.stop(slot.program)

    @staticmethod
    def read(slot, answers):
        chunk = slot.program.read()
        if chunk is None:
            return
        slot.size += len(chunk)
        slot.chunks.append(chunk)
        if not chunk:
            slot.ended = True
            slot.program.close()
        elif slot.size > OUTPUT_LIMIT:
            answers[slot.user] = no_answer('bad-output', bytes=slot.size)

    def finish(self, slot, answers):
        """It has closed its output. Its answer counts once it has ended too."""
        code = slot.program.poll()
        if code is None:
            slot.pause = min(slot.pause * 2, POLL)
            return
        self.bury(slot)
        answers[slot.user] = Answer(None, code, b''.join(slot.chunks), None, {}, '')


# ------------------------------------------------------------------------------------------- what the calls say

#: A listing's lines, as donewatch_list.py writes them. A time may be one that no file should have: in_time().
F_LINE = re.compile(rb'F ([0-9]{1,3}) ([0-9a-f]{1,8}) ([0-9]{1,10}) ([0-9]{1,20}) (-?[0-9]{1,30}) ([0-9]{1,4}) '
                    rb'([0-9]{1,4}) (whole|entries|markers)')
M_LINE = re.compile(rb'M ([0-9]{1,3}) ([0-9a-f]{1,8}) ([0-9]{1,20}) (-?[0-9]{1,30}) ([0-9]{1,19}) '
                    rb'((?:DONE|BLOCKED|QUESTION|QUESTIONS)-[A-Za-z0-9][A-Za-z0-9._-]{0,95})')
E_LINE = re.compile(rb'E ([0-9]{1,3}) (E[A-Z0-9]{1,30}|LINK|NOTDIR|deadline|output-full)')
FOLDER_NAMES, FOLDER_MARKERS = 1024, 64
#: What an E line means, by its word; every other errno name is an io-error. A folder that is not there is a fact, and
#: not a reason of the closed set: MISSING.
MISSING = 'missing'
E_REASONS = {'ENOENT': MISSING, 'EACCES': 'no-permission', 'EPERM': 'no-permission', 'LINK': 'symlink',
             'NOTDIR': 'not-directory', 'ENOTDIR': 'not-directory', 'ELOOP': 'symlink', 'deadline': 'deadline',
             'output-full': 'output-full'}
UNFINISHED = ('deadline', 'output-full')
#: The fallback without the helper. Its format has the inode, the size and the whole time, which v1's has not.
STAT_FORMAT = '--printf=%f %i %s %.9Y %n\\n'
STAT_LINE = re.compile(rb'([0-9a-f]{1,8}) ([0-9]{1,20}) ([0-9]{1,19}) (-?[0-9]{1,20})\.([0-9]{9}) (/.*)')

#: What is known of one folder. ``reason``: None if it was looked into, else MISSING or one of the closed set, with the
#: errno's name in ``error`` for an io-error. ``whole``: every name in it was read, so one that is not here is gone.
#: ``markers``: {name: Marker}, regular files only. ``faults``: {name: reason} of what is there and is no marker, and
#: under None the folder's own. ``limited``: the names or the markers were too many. ``odd``: how many bad names.
Look = collections.namedtuple('Look', 'reason error whole mtime markers faults limited odd')
Marker = collections.namedtuple('Marker', 'inode mtime size')


class NoEvidence(Exception):
    """A call ended, but its answer does not count. What it said is not shown: ``evidence`` has numbers only."""

    def __init__(self, reason, code, output):
        super().__init__(reason)
        self.reason, self.evidence = reason, {'code': code, 'bytes': len(output)}


def no_look(reason, error=None):
    return Look(reason, error, False, None, {}, {}, False, 0)


def in_time(mtime):
    """A lane can give a file any time. One before 1970, or of more than 63 bits, is not used; the rest still counts."""
    return 0 <= mtime <= MTIME_MAX


def known_mode(mode):
    return mode <= MODE_MAX and stat.S_IFMT(mode) in FILE_TYPES


def file_fault(mode, mtime):
    """Why what has a marker's name is no marker, or None."""
    if not stat.S_ISREG(mode):
        return 'symlink' if stat.S_ISLNK(mode) else 'not-regular'
    return None if in_time(mtime) else 'bad-output'


class ListCall:
    """The call of the helper for one lane user, and the strict reading of its answer."""

    def __init__(self, user, folders):
        self.user, self.folders = user, list(folders)
        self.argv = [SUDO, '-n', '-u', user, '--', LIST_HELPER] + self.folders

    def read(self, code, output):
        """``{folder: Look}``, or NoEvidence. Only exit code 0 counts, whatever the output looks like.

        The helper ends itself by an alarm that nobody switches off, so even a whole answer can come with -14. And what
        it prints with another code is not looked at: the line of a refusal may be there or not.
        """
        if code != 0:  # sudo ends with 1 if it refuses, and says so on stderr
            raise NoEvidence('route-failed' if code == 1 and not output else 'bad-output', code, output)
        looks = self.parse(output)
        if looks is None:
            raise NoEvidence('bad-output', code, output)
        return dict(zip(self.folders, looks))

    def parse(self, output):
        *lines, last, rest = output.split(b'\n') if output.count(b'\n') > 1 else (b'', b'', b'?')
        if rest or last != b'END %d' % len(self.folders):
            return None
        looks = []
        for line in lines:
            marker = M_LINE.fullmatch(line)
            if marker:
                index, inode, mtime, size = (int(marker.group(n)) for n in (1, 3, 4, 5))
                mode, name = int(marker.group(2), 16), marker.group(6).decode('ascii')
                if not looks or index != len(looks) - 1 or looks[-1].reason:
                    return None  # it does not follow the F line of its folder
                markers, faults = looks[-1].markers, looks[-1].faults
                if not known_mode(mode) or inode >= 2 ** 64 or size > MTIME_MAX or name in markers or name in faults \
                        or len(markers) + len(set(faults) - {None}) >= FOLDER_MARKERS:
                    return None
                fault = file_fault(mode, mtime)
                if fault:
                    faults[name] = fault
                else:
                    markers[name] = Marker(inode, mtime, size)
                continue
            look = self.folder_look(line, len(looks))
            if look is None:
                return None
            looks.append(look)
        return looks if len(looks) == len(self.folders) else None

    @staticmethod
    def folder_look(line, index):
        """The Look of an F or E line that must be that of folder ``index``, or None."""
        failed, found = E_LINE.fullmatch(line), F_LINE.fullmatch(line)
        if not (failed or found) or int((failed or found).group(1)) != index:
            return None
        if failed:
            word = failed.group(2).decode('ascii')
            if word not in E_REASONS and word not in errno.errorcode.values():
                return None
            reason = E_REASONS.get(word, 'io-error')
            # A folder that is not there was looked at to its end: it has no entries.
            return no_look(reason, word if reason == 'io-error' else None)._replace(whole=reason == MISSING)
        uid, inode, mtime, names, odd = (int(found.group(n)) for n in (3, 4, 5, 6, 7))
        mode = int(found.group(2), 16)
        if mode > MODE_MAX or not stat.S_ISDIR(mode) or uid >= 2 ** 32 or inode >= 2 ** 64 \
                or not odd <= names <= FOLDER_NAMES:
            return None
        ended, good = found.group(8), in_time(mtime)
        return Look(None, None, ended == b'whole', mtime if good else None, {}, {} if good else {None: 'bad-output'},
                    ended != b'whole', odd)


def list_folders(folders, cursor):
    """The folders of one user's call, in its order: the alphabet's, from ``cursor`` on and round.

    The cursor is the name of a folder. If that one is not watched any more, the call starts at the one after it.
    """
    ordered = sorted(set(folders))
    start = bisect.bisect_left(ordered, cursor) if cursor else 0
    return ordered[start:] + ordered[:start]


def next_cursor(folders, looks):
    """Where the next call of this user starts, or None: at the beginning, for this one finished every folder.

    It is the first folder that was not finished. If that one was the first of this call, it had a whole call to itself,
    and the next one starts after it: otherwise it would hide all the others for good.
    """
    for place, folder in enumerate(folders):
        if looks[folder].reason in UNFINISHED:
            return folders[place or 1 % len(folders)]
    return None


class StatCall:
    """Without the helper: one call of stat for the exact names of one user's lines, and the reading of its answer."""

    def __init__(self, user):
        self.user, self.chains, self.names = user, {}, {}

    @staticmethod
    def marker_names(tag):
        return ['DONE-' + tag, 'BLOCKED-%s.md' % tag, 'BLOCKED-' + tag, 'QUESTION-%s.md' % tag]

    def with_line(self, users, line):
        """A copy of this call that looks for the markers of ``line`` too."""
        other = StatCall(self.user)
        other.chains, other.names = dict(self.chains), {folder: dict(names) for folder, names in self.names.items()}
        for folder in watched_folders(users, line)[0]:
            other.chains[folder] = Watcher.chain(root_below(users[line.user], folder), folder)
            other.names.setdefault(folder, {}).update(dict.fromkeys(self.marker_names(line.tag)))
        return other

    def count(self):
        return sum(map(len, self.names.values()))

    @property
    def folders(self):
        return list(self.chains)

    @property
    def argv(self):
        paths = [chain[0] for chain in self.chains.values()]
        for folder, chain in self.chains.items():
            paths += chain[1:] + [folder + '/' + name for name in self.names[folder]]
        return [SUDO, '-n', '-u', self.user, '--', STAT, STAT_FORMAT, '--'] + list(dict.fromkeys(paths))

    def read(self, code, output):
        """``{folder: Look}``, or NoEvidence. v1's rules: exit code 0 or 1, for a marker that is not there gives 1.

        No Look is whole: a name without a record may be there and hidden, so nothing is ever shown to be gone.
        """
        asked = set(self.argv[self.argv.index(STAT_FORMAT) + 2:])
        if code == 1 and not output:  # a refused sudo; if a root had been there, it would have a record
            raise NoEvidence('route-failed', code, output)
        seen = self.records(output, asked) if code in (0, 1) and output.endswith(b'\n') else None
        if seen is None or not all(chain[0] in seen for chain in self.chains.values()) \
                or (code == 0 and len(seen) != len(asked)):
            raise NoEvidence('bad-output', code, output)
        return {folder: self.look(folder, chain, seen) for folder, chain in self.chains.items()}

    @staticmethod
    def records(output, asked):
        """``{path: (mode, inode, size, mtime)}``, or None."""
        seen = {}
        for line in output[:-1].split(b'\n'):
            match = STAT_LINE.fullmatch(line)
            path = match and match.group(6).decode('utf-8', 'replace')
            if not match or path not in asked or path in seen:
                return None
            mode, inode, size = int(match.group(1), 16), int(match.group(2)), int(match.group(3))
            seconds, rest = match.group(4), int(match.group(5))
            if not known_mode(mode) or inode >= 2 ** 64 or size > MTIME_MAX:
                return None
            # Before 1970 the sign may stand before a zero. Which way the rest counts does not matter: it is not used.
            seen[path] = mode, inode, size, -1 if seconds.startswith(b'-') else int(seconds) * 10 ** 9 + rest
        return seen

    def look(self, folder, chain, seen):
        for one in chain:  # root first
            if one not in seen:
                return no_look(MISSING)
            if not stat.S_ISDIR(seen[one][0]):
                return no_look('symlink' if stat.S_ISLNK(seen[one][0]) else 'not-directory')
        mtime, markers, faults = seen[folder][3], {}, {}
        if not in_time(mtime):
            mtime, faults[None] = None, 'bad-output'
        for name in self.names[folder]:
            found = seen.get(folder + '/' + name)
            if found:
                fault = file_fault(found[0], found[3])
                if fault:
                    faults[name] = fault
                else:
                    markers[name] = Marker(found[1], found[3], found[2])
        return Look(None, None, False, mtime, markers, faults, False, 0)


def stat_calls(config, lines):
    """``({user: StatCall}, {user: how many of its lines are left out})``: v1's ceiling holds for all calls together."""
    calls, left_out = {}, collections.Counter()
    total = 0
    for line in lines:
        call = calls.get(line.user, StatCall(line.user))
        wider = call.with_line(config['users'], line)
        count = total - call.count() + wider.count()
        if count > CEILINGS['markers'] or sum(len(one) + 1 for one in wider.argv) > config['limits']['arg_bytes']:
            left_out[line.user] += 1
        else:
            calls[line.user], total = wider, count
    return calls, dict(left_out)


def helper_fault(path=LIST_HELPER, lstat=os.lstat):
    """None if the installed helper may be run, or ``('absent' or 'unsafe', the path that shows it)``.

    Every folder above it must be a real one of root's that nobody else can write: whoever can change a name on the way
    chooses the program. A sticky folder is no exception.
    """
    parts = path[1:].split('/')
    for count in range(len(parts) + 1):
        here = '/' + '/'.join(parts[:count])
        try:
            info = lstat(here)
        except FileNotFoundError:
            return 'absent', here
        except OSError:
            return 'unsafe', here
        good = stat.S_ISDIR(info.st_mode) if count < len(parts) else \
            stat.S_ISREG(info.st_mode) and info.st_mode & stat.S_IXOTH
        if not good or info.st_uid != 0 or info.st_mode & 0o022:
            return 'unsafe', here
    return None


# ------------------------------------------------------------------------------------- the own user's lookup

#: What open_folder() meets where a real folder should be: a link (which error it is depends on the system), or a file.
NOT_A_FOLDER = {errno.ENOTDIR, errno.ELOOP}
#: Ordinary: it is not there (yet), or this user may not look. It gets no record, as stat gives none.
NO_RECORD = {errno.ENOENT, errno.EACCES}
#: The child's answer: one line per watch. These words, or SEEN and a field for each path that was asked for.
REFUSALS = ('refused-not-directory', 'refused-root-not-own')
VOID, SEEN, OWN, ABSENT = b'void', b'seen', b'own', b'-'
FIELD = re.compile(rb'([0-9a-f]{1,8}):([0-9]{1,19})')
#: What Child.reap() gives for a child whose exit status nobody can confirm. It is never a success.
LOST = 'lost'
#: Linux lists a process's open descriptors here.
OPEN_FDS = '/proc/self/fd'


def open_folder(name, within=None):
    """A descriptor of a real directory; ``name`` is one component below the descriptor ``within``, if that is given.

    A link is an error (NOT_A_FOLDER) and is not followed.
    """
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=within)


def open_own_root(root):
    """``(descriptor, None)`` of a root SHOWN to be a real directory of this program's user, or ``(None, reason)``."""
    try:
        fd = open_folder(root)
    except OSError as error:
        return None, 'refused-not-directory' if error.errno in NOT_A_FOLDER else 'refused-root-not-own'
    own = False
    try:
        own = os.fstat(fd).st_uid == os.getuid()
    except OSError:
        pass  # so it is not shown
    finally:
        if not own:  # after any exception too
            with contextlib.suppress(OSError):
                os.close(fd)
    return (fd, None) if own else (None, 'refused-root-not-own')


def close_all(fds):
    """Close every one, whatever happens to the others; the first OSError, or None."""
    first = None
    for fd in fds:
        try:
            os.close(fd)
        except BaseException as error:
            first = first or error
    if first is not None and not isinstance(first, OSError):
        raise first
    return first


def in_domain(mode, mtime):
    """Whether both fields hold what a file can have; if not, the record is no evidence."""
    return 0 <= mtime <= MTIME_MAX and mode <= MODE_MAX and stat.S_IFMT(mode) in FILE_TYPES


class Child:
    """Runs one function in a forked child: the bytes it returns, or None if they did not come whole and in time.

    A look at a hung mount can block in the kernel, so it must not be made in this process. The child is this same
    program: it executes nothing, so there is no program or argument to choose. It is killed at the limit. If even that
    does not end it, the wait ends anyway and no second child is made until it has gone (as with Runner).
    """

    def __init__(self):
        self.left = None  # the child, from the fork until it is known to have gone
        self.alone = False  # whether another thread in this process forbids a look; main() sets it
        self.broke = None  # what broke in this process during the last look, for a line of the log

    def __call__(self, work, timeout):
        self.broke = None
        try:
            return self.launch(work, timeout)
        except Exception as error:  # whatever broke, the answer did not come whole; the pass counts that and goes on
            self.broke = diagnosis(error)
            return None

    def launch(self, work, timeout):
        if self.left is not None and self.reap(self.left, 0) is None:
            return None
        self.left = None
        deadline = time.monotonic() + timeout
        ends = []  # the ends of the pipe this process still has to close: the reader, then the writer
        ignored = sigchld_ignored()

        def start():
            if ignored:
                set_sigchld(signal.SIG_DFL)
            ends.extend(os.pipe())
            me = os.getpid()
            try:
                self.left = os.fork()
                if self.left == 0:
                    self.run(work, ends[1])
            finally:
                if os.getpid() != me:  # the child must never act as its parent, whatever happened to it
                    os._exit(1)
            os.close(ends.pop())

        def listen(before):
            def check():
                stop_if_interrupted(before)
            # closefd=False: the reader is never handed over, it stays in ``ends``.
            with os.fdopen(ends[0], 'rb', closefd=False) as stream:
                output = Runner.collect(stream, deadline, check)
            status = None if output is None else self.reap(self.left, deadline - time.monotonic(), check)
            if status is not None:
                self.left = None  # it has gone, so nothing may be sent to its number any more
            return output if status == 0 else None

        def close():
            # Once each: a close that fails has freed the number all the same, and it may be another file's by now.
            fds, ends[:] = list(ends), []
            error = close_all(fds)
            if error:
                raise error

        def restore():
            if ignored:
                set_sigchld(signal.SIG_IGN)
        return guarded(start, listen, self.kill, self.bury, close, restore, alone=self.alone)

    def kill(self):
        """Kill the child, unless it has ended. If the wait fails, it is killed all the same."""
        if self.left is None:
            return
        ended = None
        try:
            ended = self.reap(self.left, 0)
        finally:
            if ended is None:  # still ours, so its number is no other process's
                os.kill(self.left, signal.SIGKILL)
            else:
                self.left = None

    def bury(self):
        if self.left is not None and self.reap(self.left, KILL_WAIT) is not None:
            self.left = None

    @staticmethod
    def run(work, writer):
        """The child's whole life; it never returns. A child that hangs must hold nothing of this program's.

        It was born with copies of all descriptors, and a copy of a lock file's keeps the lock. So it closes all but the
        pipe FIRST, before anything that can block. It closes what the system lists, not what the limit on descriptors
        suggests: the limit may have been lowered since one was opened. Without that list, or if a close fails, it does
        not look. It is born with the interrupts blocked and never unblocks them; SIGKILL ends it all the same.
        """
        code = 1
        try:
            for name in os.listdir(OPEN_FDS):
                if int(name) != writer:
                    try:
                        os.close(int(name))
                    except OSError as error:
                        if error.errno != errno.EBADF:  # EBADF: the one that made the list, closed already
                            os._exit(code)
            if writer <= 2:  # this program was started without a standard stream: that place is not the pipe's
                low, writer = writer, os.dup2(writer, 3)
                os.close(low)
            while os.open(os.devnull, os.O_RDWR) < 2:  # the lowest free numbers: stdin, stdout and stderr
                pass
            answer = work()
            while answer:
                answer = answer[os.write(writer, answer):]
            code = 0
        finally:
            os._exit(code)  # no exception, no exit handler and no buffered output of the parent gets past this

    @staticmethod
    def reap(pid, seconds, check=None):
        """The child's wait status once it has ended, LOST if nobody can tell it any more, or None if it still runs."""
        deadline, pause = time.monotonic() + seconds, 0.0005
        while True:
            if check:
                check()  # before the look: what that finds must reach the caller
            try:
                ended, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:  # it has gone, and somebody else was told how it ended
                return LOST
            if ended:
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            pause = min(pause * 2, remaining, 0.05)
            time.sleep(pause)


def _own_user():
    try:
        import pwd  # lazily: not a module-level import
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, AttributeError):
        return None


class Watcher:
    def __init__(self, config_path, clock=time.time, monotonic=time.monotonic, out=None, own_user=None,
                 call_timeout=CALL_TIMEOUT, runner=None):
        if os.name != 'posix':  # before anything is looked at
            raise Refused('the permissions of the config folder cannot be checked on this system')
        # Resolved ONCE, as the kernel would (a link before a '..' counts): the config and every file beside it are
        # opened under this one checked folder, never under the path as it was given.
        folder, name = os.path.split(config_path)
        try:
            os.stat(folder or os.curdir)  # realpath alone would take 'missing/..' or 'file/..', which lead nowhere
            self.home = os.path.realpath(folder or os.curdir, strict=True)
        except FileNotFoundError:
            raise
        except OSError:
            raise Refused('the config folder cannot be checked')
        check_home(self.home)
        self.config = load_config(self.path(name))
        self.clock, self.monotonic = clock, monotonic
        self.out = out or (lambda line: print(line, flush=True))
        self.own_user = own_user if own_user is not None else _own_user()
        self.call_timeout = call_timeout
        self.runner = runner or Runner()  # only the tests give one; the CLI never does
        self.child = Child()

    def path(self, name):
        return os.path.join(self.home, name)

    # ------------------------------------------------------------------------------------------ the watch model

    def root_of(self, user, folder):
        """The configured root ``folder`` lies 1 to 3 plain segments below, or a refusal."""
        if not isinstance(user, str) or not USER.fullmatch(user):
            raise Refused('that is not a configured lane user')
        if user not in self.config['users']:
            raise Refused('%s is not a configured lane user' % user)
        if not closed_path(folder):
            raise Refused('the folder is not an absolute plain path (letters, digits, . _ - only; no ..)')
        root = root_below(self.config['users'][user], folder)
        if root:
            return root
        raise Refused('the folder must be 1 to %d plain folders below a root configured for %s'
                      % (MAX_SEGMENTS, user))

    def check_watch(self, watch):
        """Raise Refused if a watch (from add, or from the state file) is outside the closed model."""
        self.root_of(watch['user'], watch['dir'])
        if not isinstance(watch['done'], str) or not DONE.fullmatch(watch['done']):
            raise Refused('the DONE marker must be named DONE-<tag> (letters, digits, . _ -)')
        blocked = watch['blocked']
        if not isinstance(blocked, list) or len(blocked) > MAX_SIBLINGS:
            raise Refused('a watch takes at most %d sibling names' % MAX_SIBLINGS)
        for name in blocked:
            if not isinstance(name, str) or not SIBLING.fullmatch(name):
                raise Refused('a sibling must be named BLOCKED-, QUESTION- or QUESTIONS-<tag>')
        if len(set(blocked)) != len(blocked):
            raise Refused('a sibling name is given twice')
        ttl = watch['ttl']
        if not isinstance(ttl, int) or isinstance(ttl, bool) or \
                not TTL_MIN_HOURS * 3600 <= ttl <= TTL_MAX_HOURS * 3600:
            raise Refused('the TTL must be %d to %d hours' % (TTL_MIN_HOURS, TTL_MAX_HOURS))
        at = watch['registered_at']
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            raise Refused('the registration time is not a number')
        if not REGISTERED_MIN <= at <= self.clock() + REGISTERED_AHEAD:  # NaN fails both comparisons
            raise Refused("the registration time is before 2020 or more than a day ahead of this host's clock")

    def check_caps(self, watches):
        limits = self.config['limits']
        if len(watches) > limits['watches']:
            raise Refused('%d watches are registered; the cap is %d' % (len(watches), limits['watches']))
        markers = sum(1 + len(w['blocked']) for w in watches)
        if markers > limits['markers']:
            raise Refused('%d markers would be watched; the cap is %d markers' % (markers, limits['markers']))
        for call in self.plan_calls(watches):
            size = sum(len(arg.encode('utf-8')) + 1 for arg in call.argv)
            if size > limits['arg_bytes']:
                raise Refused('the call for %s would be %d bytes; the cap is %d' % (call.user, size, limits['arg_bytes']))

    # -------------------------------------------------------------------------------------------------- state

    def load_state(self, caps=True):
        """The watches, each checked against the closed model and the caps; an absent state is no watches.

        ``list`` and ``remove`` pass ``caps=False``, so a state over a lowered cap can be pruned by hand.
        """
        try:
            document = read_json(self.path(STATE_NAME), 'the state file')
        except FileNotFoundError:
            return []
        if not isinstance(document, dict):
            raise Refused('the state file is not a donewatch state')
        if type(document.get('schema')) is not int or document['schema'] != STATE_SCHEMA:
            raise Refused('the state file has no schema this program knows (it knows %d)' % STATE_SCHEMA)
        if set(document) != {'schema', 'watches'} or not isinstance(document['watches'], list):
            raise Refused('the state file is not a donewatch state')
        watches = []
        for number, watch in enumerate(document['watches'], 1):
            fields = {'id', 'user', 'dir', 'done', 'blocked', 'registered_at', 'ttl'}
            if not isinstance(watch, dict) or set(watch) != fields or not isinstance(watch['id'], str) \
                    or not WATCH_ID.fullmatch(watch['id']):
                raise Refused('watch %d of the state file is not a watch' % number)
            try:
                self.check_watch(watch)
            except Refused as error:
                # Name the id, never the path: the path is exactly what failed the closed pattern.
                raise Refused('watch %s of the state file is refused: %s' % (watch['id'], error))
            watches.append(watch)
        if len({w['id'] for w in watches}) != len(watches):
            raise Refused('the state file holds one watch id twice')
        if caps:
            try:
                self.check_caps(watches)
            except Refused as error:
                raise Refused('the state file is over a cap: %s' % error)
        return watches

    def save_state(self, watches):
        temporary = self.path('%s.tmp-%d-%s' % (STATE_NAME, os.getpid(), secrets.token_hex(4)))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump({'schema': STATE_SCHEMA, 'watches': watches}, handle, indent=1, sort_keys=True)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path(STATE_NAME))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def state_lock(self):
        return file_lock(self.path(LOCK_NAME))

    def run_lock(self):
        return file_lock(self.path(RUN_LOCK_NAME), blocking=False, busy='a donewatch run is already running')

    def watches(self, caps=True):
        with self.state_lock():
            return self.load_state(caps)

    def add(self, user, folder, done, blocked=(), ttl_hours=TTL_DEFAULT_HOURS):
        if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, int) or \
                not TTL_MIN_HOURS <= ttl_hours <= TTL_MAX_HOURS:
            raise Refused('the TTL must be %d to %d hours' % (TTL_MIN_HOURS, TTL_MAX_HOURS))
        blocked = list(blocked)
        if len(blocked) > MAX_SIBLINGS:
            raise Refused('a watch takes at most %d sibling names (BLOCKED-, QUESTION-, QUESTIONS-)' % MAX_SIBLINGS)
        watch = {'id': 'w-' + secrets.token_hex(6), 'user': user, 'dir': folder, 'done': done, 'blocked': blocked,
                 'registered_at': self.clock(), 'ttl': ttl_hours * 3600}
        self.check_watch(watch)
        root = self.root_of(user, folder)
        if user == self.own_user:
            answer = self.child(lambda: self.root_answer(root), self.call_timeout)
            if answer in (None, VOID):
                raise Refused('the root %s could not be looked at (%s)' % (root, self.child.broke or
                              'that failed, or took more than %g seconds' % self.call_timeout))
            if answer != OWN:
                raise Refused('the root %s is not shown to be a real folder that belongs to %s, the user this program '
                              'runs as; register the lane user who owns it instead' % (root, user))
        with self.state_lock():
            watches = self.load_state()
            limits = self.config['limits']
            if len(watches) >= limits['watches']:
                raise Refused('%d watches are registered (the cap); remove one or let fired and stale ones be '
                              'pruned by the next pass' % len(watches))
            try:
                self.check_caps(watches + [watch])
            except Refused as error:
                raise Refused('%s; remove a watch or let the next pass prune' % error)
            self.save_state(watches + [watch])
        return watch['id']

    def remove(self, watch_id):
        with self.state_lock():
            watches = self.load_state(caps=False)
            kept = [w for w in watches if w['id'] != watch_id]
            if len(kept) == len(watches):
                raise Refused('no watch has that id')
            self.save_state(kept)

    # --------------------------------------------------------------------------------------------------- a pass

    @staticmethod
    def chain(root, folder):
        """Every directory from the root down to ``folder``, root first."""
        found, current = [root], root
        for segment in folder[len(root) + 1:].split('/'):
            current = current + '/' + segment
            found.append(current)
        return found

    def plan_calls(self, watches):
        """ONE call per lane user that has watches: the user's roots (sentinels), the directories, the markers.

        The program's own user gets none: own_looks() is its lookup.
        """
        by_user = {}
        for watch in watches:
            if watch['user'] != self.own_user:
                by_user.setdefault(watch['user'], []).append(watch)
        calls = []
        for user in sorted(by_user):
            roots, paths = [], []
            for watch in by_user[user]:
                root = self.root_of(user, watch['dir'])
                if root not in roots:
                    roots.append(root)
                paths.extend(self.chain(root, watch['dir'])[1:])
                paths.extend(watch['dir'] + '/' + name for name in [watch['done']] + watch['blocked'])
            ordered = list(dict.fromkeys(roots + paths))
            calls.append(Call(user, [SUDO, '-n', '-u', user, '--', STAT, PRINTF, '--'] + ordered, roots))
        return calls

    def call(self, call):
        """``{path: (mode, mtime)}`` from one call, or None when the call is not evidence.

        The answer counts only when it is whole: complete lines, each one a record of a path that was asked for, no
        path twice, every field within its domain, every root there, and every path there when the exit code is 0.
        Exit 1 is ordinary: a marker that does not exist yet has no record. What a missing DIRECTORY record means is
        judge()'s to say. NotLaunched passes through: run_pass() counts it.
        """
        asked = set(call.argv[call.argv.index(PRINTF) + 2:])
        try:
            answer = self.runner(call.argv, self.call_timeout)
        except (OSError, subprocess.SubprocessError, Unsure) as error:
            self.say_failed(call.user, diagnosis(error))
            return None
        if answer is None:
            return None
        code, output = answer
        if code not in (0, 1) or not output.endswith(b'\n'):  # a cut last line could name a shorter sibling
            return None
        seen = {}
        for line in output[:-1].split(b'\n'):
            match = RECORD.fullmatch(line)
            path = match and match.group(3).decode('utf-8', 'replace')
            if not match or path not in asked or path in seen:
                return None
            mode, mtime = int(match.group(1), 16), int(match.group(2))
            if not in_domain(mode, mtime):
                return None
            seen[path] = (mode, mtime)
        # A refused sudo exits 1 like a missing path does: only the roots' own records prove the call ran.
        if not all(root in seen for root in call.roots) or (code == 0 and len(seen) != len(asked)):
            return None
        return seen

    # The next four run in the child.

    @staticmethod
    def root_answer(root):
        fd, reason = open_own_root(root)
        if reason:
            return reason.encode('ascii')
        return VOID if close_all([fd]) else OWN  # as in look(): a failed close voids it

    def answer(self, watches):
        """One line per watch, in their order; own_looks() reads it."""
        lines = []
        for watch in watches:
            reason, seen = self.look(watch)
            if reason:
                lines.append(reason.encode('ascii'))
            elif seen is None:
                lines.append(VOID)
            else:
                lines.append(b' '.join([SEEN] + [b'%x:%d' % seen[path] if path in seen else ABSENT
                                                 for path in self.asked(watch)]))
        return b''.join(line + b'\n' for line in lines)

    def look(self, watch):
        """The own user's lookup for one watch: ``(reason, seen)``.

        ``reason`` refuses the watch: its root is not shown to be ours, and nothing below it was looked at, or something
        that is no folder of the root's own mount is on the way. ``seen`` is as from call(), for this watch alone; None
        is no evidence.
        """
        root = self.root_of(watch['user'], watch['dir'])
        fd, reason = open_own_root(root)
        if reason:
            return reason, None
        held = [fd]
        try:
            reason, seen = self.walk(watch, root, held)
        except OSError:
            reason, seen = None, None
        finally:
            failed = close_all(held)
        if failed or (seen is not None and not all(in_domain(*fields) for fields in seen.values())):
            return None, None
        return reason, seen

    def walk(self, watch, root, held):
        """From the root's descriptor down; each one opened is added to ``held``, for look() to close.

        Every step starts at the descriptor of the folder before it, so no link, planted before or meanwhile, can lead
        the look out of the root. An error that says nothing about the watch is raised.
        """
        info = os.fstat(held[0])
        device, seen = info.st_dev, {}

        def record(path, info):
            seen[path] = (info.st_mode, info.st_mtime_ns // 10 ** 9)
        record(root, info)
        for folder in self.chain(root, watch['dir'])[1:]:
            try:
                held.append(open_folder(os.path.basename(folder), held[-1]))
            except OSError as error:
                if error.errno in NOT_A_FOLDER:
                    return 'refused-not-directory', None
                if error.errno in NO_RECORD:
                    return None, seen
                raise
            info = os.fstat(held[-1])
            if info.st_dev != device:  # something is mounted here: not the root's own folder
                return 'refused-not-directory', None
            record(folder, info)
        for name in [watch['done']] + watch['blocked']:
            try:
                record(watch['dir'] + '/' + name, os.stat(name, dir_fd=held[-1], follow_symlinks=False))
            except OSError as error:
                if error.errno not in NO_RECORD:
                    raise
        return None, seen

    def asked(self, watch):
        """The paths of one watch, in the order of the child's fields: the root, the folders, the markers."""
        return self.chain(self.root_of(watch['user'], watch['dir']), watch['dir']) + \
            [watch['dir'] + '/' + name for name in [watch['done']] + watch['blocked']]

    def own_looks(self, watches):
        """``{watch id: (reason, seen)}`` from ONE child for all watches of the own user, or None: no evidence.

        As with call(), the answer counts only when it is whole: a line for each watch, a field for each path, every
        field within its domain, every root there.
        """
        if not watches:
            return {}
        output = self.child(lambda: self.answer(watches), self.call_timeout)
        if self.child.broke:
            self.say_failed(self.own_user, self.child.broke)
        if output is None or not output.endswith(b'\n'):
            return None
        lines = output[:-1].split(b'\n')
        if len(lines) != len(watches):
            return None
        looks = {}
        for watch, line in zip(watches, lines):
            word, *fields = line.split(b' ')
            paths, seen = self.asked(watch), {}
            if not fields and word == VOID:
                looks[watch['id']] = None, None
                continue
            if not fields and word.decode('ascii', 'replace') in REFUSALS:
                looks[watch['id']] = word.decode('ascii'), None
                continue
            if word != SEEN or len(fields) != len(paths) or fields[0] == ABSENT:
                return None
            for path, field in zip(paths, fields):
                if field == ABSENT:
                    continue
                match = FIELD.fullmatch(field)
                record = match and (int(match.group(1), 16), int(match.group(2)))
                if not match or not in_domain(*record):
                    return None
                seen[path] = record
            looks[watch['id']] = None, seen
        return looks

    def judge(self, watch, seen, now):
        """``('fired', [(kind, path, mtime)])``, ``('refused', reason)``, ``('stale', None)`` or ``(None, None)``."""
        if seen is not None:
            root = self.root_of(watch['user'], watch['dir'])
            whole = True
            for directory in self.chain(root, watch['dir']):  # root first
                if directory not in seen:
                    whole = False  # not there, or gone meanwhile: no evidence for this watch, whatever follows
                    break
                if not stat.S_ISDIR(seen[directory][0]):
                    return 'refused', 'refused-not-directory'
            fired = []
            for kind, name in [('done', watch['done'])] + [('blocked', n) for n in watch['blocked']]:
                path = watch['dir'] + '/' + name
                if whole and path in seen:
                    if not stat.S_ISREG(seen[path][0]):
                        return 'refused', 'refused-not-regular'
                    fired.append((kind, path, seen[path][1]))
            if fired:
                return 'fired', fired
        if now - watch['registered_at'] >= watch['ttl']:
            return 'stale', None
        return None, None

    def run_pass(self):
        """One pass; returns its counts, or None if it was aborted. Lines first, then the pruned state is saved."""
        started, now = self.monotonic(), self.clock()
        when = stamp(now)
        try:
            with self.state_lock():
                watches = self.load_state()
        except Refused as error:
            self.say('%s donewatch pass ABORTED state: %s' % (when, error))
            return None
        users = {w['user'] for w in watches}
        lanes = users - {self.own_user}  # the users a call may be made for
        counts = {'watches': len(watches), 'users': len(users), 'calls': 0, 'launched': 0, 'sudo': 0, 'fired': 0,
                  'stale': 0, 'refused': 0, 'errors': 0}
        results = {}
        for call in self.plan_calls(watches):
            if call.user not in lanes or call.user in results:  # so there are never more calls than lanes
                self.say('%s donewatch pass ABORTED calls-guard calls=%d users=%d user=%s'
                         % (when, counts['calls'] + 1, len(lanes), call.user))
                return None
            counts['calls'] += 1
            try:
                seen = self.call(call)
                counts['launched'] += 1
                counts['sudo'] += 1
            except NotLaunched as error:
                seen = None
                if error.args:  # without a text nothing broke: the user's last call still runs
                    self.say_failed(call.user, diagnosis(error))
            if seen is None:
                counts['errors'] += 1
            results[call.user] = seen
        own = self.own_looks([w for w in watches if w['user'] == self.own_user])
        if own is None or (None, None) in own.values():
            counts['errors'] += 1  # one for the user, as for a lane user's call
        pruned, lines = set(), []
        for watch in watches:
            reason, seen = (own or {}).get(watch['id']) or (None, results.get(watch['user']))
            verdict, detail = ('refused', reason) if reason else self.judge(watch, seen, now)
            if verdict == 'fired':
                for kind, path, mtime in detail:
                    lines.append('%s donewatch FIRED %s %s %s %s mtime=%d' % (when, kind, watch['user'], path,
                                                                             watch['id'], mtime))
                    counts['fired'] += 1
            elif verdict == 'refused':
                lines.append('%s donewatch REFUSED %s %s %s %s' % (when, detail, watch['user'], watch['dir'], watch['id']))
                counts['refused'] += 1
            elif verdict == 'stale':
                lines.append('%s donewatch STALE %s %s %s' % (when, watch['user'], watch['dir'], watch['id']))
                counts['stale'] += 1
            if verdict:
                pruned.add(watch['id'])
        for line in lines:
            self.say(line)
        aborted = False
        if pruned:
            try:
                with self.state_lock():
                    current = self.load_state()
                    self.save_state([w for w in current if w['id'] not in pruned])
            except Refused as error:  # damaged since the pass began: it is left as it is, and nothing is pruned
                self.say('%s donewatch pass ABORTED state: %s' % (when, error))
                aborted = True
        counts['elapsed'] = self.monotonic() - started
        self.say('%s donewatch pass watches=%d users=%d calls=%d launched=%d sudo=%d fired=%d stale=%d refused=%d '
                 'errors=%d elapsed=%.2fs' % (when, counts['watches'], counts['users'], counts['calls'],
                                              counts['launched'], counts['sudo'], counts['fired'], counts['stale'],
                                              counts['refused'], counts['errors'], counts['elapsed']))
        return None if aborted else counts

    # ----------------------------------------------------------------------------------------------- output

    def say(self, line):
        self.out(line)
        try:
            self.append_log(line + '\n')
        except (Refused, OSError) as error:
            self.out('%s donewatch LOG-UNWRITABLE %s: %s'
                     % (stamp(self.clock()), shown(self.path(LOG_NAME), 512),
                        error if isinstance(error, Refused) else 'it cannot be written'))

    def say_failed(self, user, what):
        """Why a user has no evidence in this pass, if something broke in this process: the errors= only counts it."""
        self.say('%s donewatch LOOK-FAILED user=%s %s' % (stamp(self.clock()), user, what))

    def append_log(self, text):
        """Append to the log; rotate it first if it would pass its bound. Both files are checked before that."""
        data = text.encode('utf-8')
        log = self.path(LOG_NAME)
        with self.state_lock():
            fd = self.open_log()
            try:
                size = os.fstat(fd).st_size
                if size > LOG_MAX_BYTES:
                    raise Refused('the log file is larger than this program ever makes it; move it away')
                if size and size + len(data) > LOG_MAX_BYTES:
                    with contextlib.suppress(FileNotFoundError):
                        self.check_old_log(log + '.1')
                    os.replace(log, log + '.1')  # at most two files of the cap each
                    os.close(fd)
                    fd = -1
                    fd = self.open_log()
                if os.write(fd, data) != len(data):
                    raise Refused('the last line was written only in part')
            finally:
                if fd >= 0:
                    os.close(fd)

    def open_log(self):
        return open_private(self.path(LOG_NAME), os.O_WRONLY | os.O_APPEND, what='the log file', create=True, exact=True)

    @staticmethod
    def check_old_log(path):
        fd = open_private(path, what='the old log file', exact=True)
        try:
            if os.fstat(fd).st_size > LOG_MAX_BYTES:
                raise Refused('the old log file is larger than this program ever makes it; move it away')
        finally:
            os.close(fd)


# --------------------------------------------------------------------------------------------- register mode: a pass

NOT_WATCHED = 'not watched by this version: panes, idle lanes, loops, re-arms'
HEARTBEAT_NAME = 'donewatch.heartbeat.json'
REGISTER_INTERVAL, REGISTER_INTERVAL_MAX = 60, 300
#: Seconds: a pass that takes longer is an overrun; how soon after its start a pass is published; how long a declared
#: folder may be missing, and a change may be without a marker, before that is said.
SLOW, PUBLISHED, MISSING_FOR, CHANGED_FOR = 30, 55, 600, 900
GOOD_PASSES = 3
#: What has no hourly limit.
NEVER_DROPPED = MARKER_KINDS + DROP_KINDS + ('LOOP-STOPPED', 'REGISTER-REFUSED')
#: Said once for as long as it lasts, and not again each hour.
ONCE = ('parent-missing', 'too-deep')
FAMILIES = ('DONE-', 'BLOCKED-', 'QUESTION-', 'QUESTIONS-')
#: The bounds of the look for the own user, as in donewatch_list.py.
OWN_SECONDS, OWN_OUTPUT = 8, 200 * 1024


def limited_event(clock, lane, budget, evidence):
    key = compact(['watcher', 'RATE-LIMITED', lane, evidence['state'], budget['start']])
    return make_event(clock(), 'watcher', 'RATE-LIMITED', key, lane or None, evidence=evidence)


def within_budgets(budgets, events, clock):
    """``(events to write, [(lane, hash, kind)] of those that are dropped in silence)`` under BUDGET an hour and lane.

    The first drop of an hour is an event itself. When the hour is over, one more gives the counts. What is dropped is a
    condition that is met again on every pass, so it is counted once, by the hash of its key. An event that is let
    through gets the time at which that was decided. So whoever counts the written ones comes to the same hour.
    """
    budgets, now, kept, silent = copy.deepcopy(budgets), int(clock()), [], []

    def write(event):
        kept.append(dict(event, at=stamp(now)))
        Progress.note(budgets, kept[-1])
    for lane, budget in sorted(budgets.items()):
        if budget['dropped'] and not Memory.recent(budget['start'], now):
            counts = collections.Counter(budget['dropped'].values())
            write(limited_event(clock, lane, budget, dict(
                {'dropped_' + kind.lower().replace('-', '_'): number for kind, number in counts.items()},
                state='end', written=budget['written'], dropped=len(budget['dropped']))))
    for event in events:
        lane, kind = event['lane'] or '', event['kind']
        budget = budgets.get(lane)
        if kind in NEVER_DROPPED or not budget or budget['written'] < BUDGET \
                or not Memory.recent(budget['start'], now):
            write(event)
            continue
        name = Memory.hash(event)
        if not budget['dropped']:
            write(limited_event(clock, lane, budget, {'state': 'begin', 'limit': BUDGET, 'dropped_kind': kind,
                                                      'dropped_key': name}))
        elif name not in budget['dropped'] and len(budget['dropped']) < KEYS_MAX:
            budget['dropped'][name] = kind
            silent.append((lane, name, kind))
    return kept, silent


class Heartbeat:
    """The file that shows whether a watcher is alive, and that keeps the back-off across a restart.

    Its times are the wall clock's, for others read them. A start is not a completed pass: ``waiting_since`` is set by
    the first start and only a completed pass takes it away, so a crash loop is seen.
    """
    FIELDS = ('pass_done', 'waiting_since', 'starts', 'pass_started', 'interval', 'pid', 'at')

    def __init__(self, home, clock, interval):
        self.journal, self.clock, self.configured = Journal(home), clock, interval
        self.pass_done = self.waiting_since = self.pass_started = None
        self.starts, self.interval = 0, interval

    @classmethod
    def read(cls, journal):
        """The document, or None if there is none that can be used."""
        try:
            document = read_json(journal.path(HEARTBEAT_NAME), 'the heartbeat', 4096)
        except (FileNotFoundError, Refused, OSError):
            return None
        good = isinstance(document, dict) and set(document) == set(cls.FIELDS) \
            and all(document[name] is None or whole(document[name])
                    for name in ('pass_done', 'waiting_since', 'pass_started')) \
            and all(whole(document[name]) for name in ('starts', 'pid', 'at')) \
            and whole(document['interval'], INTERVAL_FLOOR) and document['interval'] <= REGISTER_INTERVAL_MAX
        return document if good else None

    def write(self):
        document = {name: getattr(self, name) for name in self.FIELDS[:5]}
        document.update(pid=os.getpid(), at=int(self.clock()))
        self.journal.replace(HEARTBEAT_NAME, compact(document).encode('ascii') + b'\n')

    def start(self):
        """At the start of ``run``; the caller then writes it. Returns the seconds until the first pass is due."""
        old, now = self.read(self.journal), int(self.clock())
        if old:
            self.pass_done, self.waiting_since, self.pass_started = \
                old['pass_done'], old['waiting_since'], old['pass_started']
            self.starts, self.interval = old['starts'], max(old['interval'], self.configured)
        self.waiting_since = now if self.waiting_since is None else self.waiting_since
        self.starts += 1
        passed = self.interval if self.pass_started is None else now - self.pass_started
        return self.interval - passed if 0 <= passed < self.interval else 0  # a time that lies ahead holds up nothing

    def begin(self):
        self.pass_started = int(self.clock())
        self.write()

    def complete(self):
        self.pass_done, self.waiting_since, self.starts = int(self.clock()), None, 0
        self.write()


#: What becomes of the interval and of the count of good passes, and the event that says so, if the interval changes.
Change = collections.namedtuple('Change', 'interval good_passes event')


class Patrol:
    """``run`` in register mode: passes at a fixed rate. The caller holds the run lock.

    A pass reads the register, looks into the folders of its lines, and appends one event for each thing that is new.
    The events are appended before the state is saved, so a stop at any moment loses and repeats nothing. What goes
    wrong is one event with its reason, repeated each hour at most.
    """

    def __init__(self, watcher, interval, sleep=time.sleep, batch=None):
        self.watcher, self.config, self.home = watcher, watcher.config, watcher.home
        self.clock, self.monotonic, self.sleep = watcher.clock, watcher.monotonic, sleep
        self.batch = batch or Batch(self.home)
        self.batch.alone = watcher.child.alone
        self.beat = Heartbeat(self.home, self.clock, interval)
        self.ledger = None
        #: The last good Reading of the register and of the migration list, and whether both are of this pass.
        self.readings, self.fresh = {FROM_REGISTER: None, FROM_MIGRATION: None}, False
        #: ``slow_end`` is how long the last pass took, if only the writing of its events made it an overrun.
        self.left_out, self.good_passes, self.slow_end = [], 0, 0
        #: The Change that a pass wanted to record, until it is known whether its event stands in the file.
        self.change = None
        #: Of folders, by the monotonic clock: since when it is missing, and since when it has changed; and those seen.
        self.missing, self.changed, self.seen = {}, {}, set()
        #: {ID of a line: when it was first seen, by the monotonic clock}: before the start of this process, perhaps.
        self.since = {}
        self.events, self.true_now = [], set()
        #: For Ledger.record(): the lines that an event of this pass is of, and the others of a marker's folder.
        self.whose, self.others = {}, {}

    # ------------------------------------------------------------------------------------------------ the loop

    def start(self):
        """What must be right before the first pass, or a refusal, which changes no file: not the heartbeat's either.

        Returns the seconds until the first pass is due.
        """
        due, broken = self.beat.start(), None
        try:
            self.open_ledger()
            self.ledger.catch_up()
        except (EventsFull, OSError) as error:  # the first pass tries it again, when it is due
            self.ledger, broken = None, str(error) if isinstance(error, EventsFull) else diagnosis(error)
        self.say(NOT_WATCHED)
        self.beat_or_say(self.beat.write)
        if due:
            self.say('the first pass is due in %d seconds, by the one before this start' % due)
        if broken:
            self.say('start ABORTED %s' % broken)
        return due

    def open_ledger(self):
        if self.ledger is None:
            self.ledger = Ledger(self.home, self.clock)

    def run(self, wait, once=False):
        """Pass k starts at the start of the first plus k intervals, by the monotonic clock. Returns an exit code."""
        due = self.monotonic() + wait
        while True:
            rest = due - self.monotonic()
            if rest > 0:
                self.sleep(rest)
                continue
            completed = self.run_pass()
            if once:
                return 0 if completed else 4
            due = max(due + self.beat.interval, self.monotonic())

    def say(self, text):
        self.watcher.say('%s donewatch %s' % (stamp(self.clock()), text))

    def beat_or_say(self, write):
        """A heartbeat that cannot be written goes stale, and that is seen. It stops no pass."""
        try:
            write()
        except OSError as error:
            self.say('HEARTBEAT-UNWRITABLE %s' % diagnosis(error))

    def run_pass(self):
        """True if the pass was completed. EventsFull goes on up, and ends the program."""
        started = self.monotonic()
        self.beat_or_say(self.beat.begin)
        try:
            self.open_ledger()
            self.ledger.catch_up()
            if self.change and self.change.event and self.change.event['key'] in self.progress.conditions:
                self.adopt()  # its event was written, and only the state could not be saved after it
            lines = self.read_register()
            late = self.look(lines, started)
            self.judge(lines)
            elapsed = max(self.monotonic() - started, self.slow_end)
            overrun = late or elapsed > SLOW
            self.change = self.back_off(overrun, elapsed)
            wanted = self.events + ([self.change.event] if self.change.event else [])
            events, silent = within_budgets(self.progress.budgets, wanted, self.clock)
            written = self.ledger.record(events, silent, self.whose, self.others)
            self.adopt()
            elapsed = self.monotonic() - started
            self.slow_end = elapsed if elapsed > SLOW and not overrun else 0  # the next pass counts it
        except EventsFull:
            raise
        except (Refused, OSError) as error:
            # What is known in memory may be ahead of the files now. The next pass begins with what they hold.
            self.ledger = None
            self.say('pass ABORTED %s' % (error if isinstance(error, Refused) else diagnosis(error)))
            return False
        self.say('pass lines=%d users=%d calls=%d events=%d cannot_check=%d interval=%d elapsed=%.2fs'
                 % (len(lines), len({line.user for line in lines}), self.calls, len(written),
                    sum(json.loads(key)[1] == 'CANNOT-CHECK' for key in self.true_now), self.beat.interval,
                    self.monotonic() - started))
        self.beat_or_say(self.beat.complete)
        return True

    @property
    def progress(self):
        return self.ledger.progress

    def back_off(self, overrun, elapsed):
        """The Change after a pass: twice the interval after an overrun, half of it after GOOD_PASSES without one.

        It changes nothing itself. adopt() does, once the event is recorded.
        """
        interval, good_passes = self.beat.interval, 0 if overrun else self.good_passes + 1
        if overrun:
            interval = min(interval * 2, REGISTER_INTERVAL_MAX)
        elif good_passes >= GOOD_PASSES:
            # 300 is no power of two times 60: from there it goes back by the way that it came.
            steps = [self.beat.configured]
            while steps[-1] * 2 < interval:
                steps.append(steps[-1] * 2)
            interval, good_passes = min(steps[-1], interval), 0
        if interval == self.beat.interval:
            return Change(interval, good_passes, None)
        key = compact(['watcher', 'SLOW-PASS', interval, int(self.clock())])
        return Change(interval, good_passes, self.ledger.event('SLOW-PASS', key, evidence={
            'state': 'slower' if overrun else 'faster', 'seconds': int(elapsed + 0.5), 'interval': interval,
            'bound': interval + PUBLISHED}))

    def adopt(self):
        self.beat.interval, self.good_passes, self.change = self.change.interval, self.change.good_passes, None

    # --------------------------------------------------------------------------------------------- conditions

    def condition(self, kind, reason, lane, *rest, once=False, of=(), **event):
        """An event for what is so in this pass, unless it was said within the hour, or at all if ``once``.

        ``of`` are the lines that it is of. If all of them are removed before it is written, it is not.
        """
        key = compact(['watcher', kind, reason, lane or ''] + list(rest))
        if key in self.true_now:
            return
        self.true_now.add(key)
        self.whose[lane, key] = [line_id(line) for line in of]
        then = self.progress.conditions.get(key)
        if then is None or not (once or Memory.recent(then, int(self.clock()))):
            self.events.append(self.ledger.event(kind, key, lane=lane, **event))

    def cannot(self, reason, lane, *rest, path=None, task=None, of=(), **evidence):
        self.condition('CANNOT-CHECK', reason, lane, *rest, once=reason in ONCE, of=of, path=path, task=task,
                       evidence=evidence, reasons=[reason])

    def cannot_folders(self, reason, lane, folders, path=None, **evidence):
        """One event for all folders of a call that this happened to: how many, and the first five."""
        some = {'folder_%d' % number: shown(folder, 197) for number, folder in enumerate(folders[:5], 1)}
        of = [line for line in self.by_user[lane]
              if not set(folders).isdisjoint(watched_folders(self.config['users'], line)[0])]
        self.cannot(reason, lane, path=path or folders[0], of=of, folders=len(folders), **dict(some, **evidence))

    def forget_conditions(self, looks, watching):
        """Let go of the keys whose condition is over, or nothing would ever leave the state.

        What is repeated each hour goes when its hour has passed. What is said once goes when it is seen to be over, so
        that it is news again; while a file or a folder could not be looked at, nothing of that is seen.
        """
        now, generation = int(self.clock()), token_parts(self.progress.applied)[0] if self.progress.applied else None
        for key, then in list(self.progress.conditions.items()):
            if key in self.true_now:
                continue
            try:
                parts = [str(part) for part in json.loads(key)] + [''] * 5
            except (ValueError, TypeError):
                parts = [''] * 5
            kind, reason, lane, folder = parts[1:5]
            if kind == 'REGISTER-REFUSED':
                over = self.fresh
            elif kind == 'CANNOT-CHECK' and reason in ONCE:
                look = looks.get((lane, folder))
                over = self.fresh and (reason != 'parent-missing' or (lane, folder) not in watching or
                                       look is not None and look.reason not in UNFINISHED + (MISSING,))
            elif kind == 'EVENTS-NEAR-CAP':
                over = reason != generation
            else:
                over = not Memory.recent(then, now)
            if over:
                del self.progress.conditions[key]

    # -------------------------------------------------------------------------------------------- the register

    def read_register(self):
        """The lines to watch in this pass, oldest first. A file that cannot be read stands as it was last read."""
        self.events, self.true_now, self.fresh, self.whose, self.others = [], set(), True, {}, {}
        files = {FROM_REGISTER: 'register'}
        if self.config['marker_list']:
            files[FROM_MIGRATION] = 'marker_list'
        for source, field in files.items():
            try:
                self.readings[source] = read_source(self.config, source)
            except Refused:
                self.fresh = False
                self.cannot('register-unreadable', None, source, path=self.config[field], file=source,
                            known=self.readings[source] is not None)
        progress, now = self.progress, int(self.clock())
        readings = [one for one in self.readings.values() if one]
        self.counts = counts_of([one or Reading([], [], {}, False, []) for one in self.readings.values()])
        if self.fresh:
            progress.settle(self.counts)
            for name in set(progress.lines) - set(self.counts):
                del progress.lines[name]  # it stands nowhere any more: the next line with this text is a new one
        for name in set(self.since) - set(progress.lines):
            del self.since[name]
        lines = [line for line in merged(readings) if line_id(line) not in progress.dropped]
        lines, refused = admit(lines, self.config, set(progress.lines))
        for one in [bad for part in readings for bad in part.refused] + refused:
            field = 'marker_list' if one.source == FROM_MIGRATION else 'register'
            self.condition('REGISTER-REFUSED', one.key, None, once=True, path=self.config[field], evidence={
                'source': one.source, 'number': one.number, 'reason': one.reason, 'text': one.shown})
        for line in lines:
            # The wall clock tells only how old a line was when this process first saw it: 0 for a new one. From then on
            # its age grows by the monotonic clock, so a wall clock that jumps makes no line old.
            age = max(0, now - progress.line(line_id(line), now)['first_seen'])
            self.since.setdefault(line_id(line), self.monotonic() - age)
        order = {line_id(line): place for place, line in enumerate(merged(readings))}
        return sorted(lines, key=lambda line: (progress.line(line_id(line), now)['first_seen'], order[line_id(line)]))

    # -------------------------------------------------------------------------------------------------- the look

    def look(self, lines, started):
        """Make the calls. ``self.looks`` is then {(user, folder): Look}. Returns whether the calls make an overrun."""
        self.looks, own = {}, self.watcher.own_user
        by_user = self.by_user = {}
        for line in lines:
            by_user.setdefault(line.user, []).append(line)
        users = sorted(by_user, key=lambda user: (user not in self.left_out, user))
        cursors = self.progress.cursors
        for user in set(cursors) - set(by_user) if self.fresh else ():
            del cursors[user]
        fault, calls = helper_fault(), {}
        own_left_out, own_late = \
            self.look_as_own(own, self.folders_of(own, by_user), started) if own in by_user else (False, False)
        lanes = [user for user in users if user != own]
        if fault is None:
            calls = {user: ListCall(user, self.folders_of(user, by_user)) for user in lanes}
        elif lanes:
            self.say('GLOB-UNAVAILABLE %s %s' % fault)
            self.condition('GLOB-UNAVAILABLE', fault[0], None, path=fault[1], evidence={'state': fault[0]})
            found, left_out = stat_calls(self.config, [line for line in lines if line.user != own])
            calls = {user: found[user] for user in lanes if user in found}
            for user, number in left_out.items():
                self.cannot('over-fallback-cap', user, path=self.config['register'], of=by_user[user], lines=number)
        # The events lock is not held here, and the time that it was waited for is gone from this pass, not from a call.
        self.calls = len(calls)
        answers = self.batch({user: call.argv for user, call in calls.items()},
                             CALLS_SECONDS - (self.monotonic() - started))
        self.left_out = [user for user, answer in answers.items() if answer.reason == 'pass-deadline']
        late = own_late + sum(self.read_answer(calls[user], answer) for user, answer in answers.items())
        return own_left_out or bool(self.left_out) or 0 < len(calls) + (own in by_user) <= 2 * late

    def folders_of(self, user, by_user):
        folders = [folder for line in by_user[user] for folder in watched_folders(self.config['users'], line)[0]]
        return list_folders(folders, self.progress.cursors.get(user))

    def read_answer(self, call, answer):
        """Take in one lane's answer. Returns whether it came too late, or not from every folder in time."""
        if answer.text:
            self.watcher.say_failed(call.user, answer.text)
        if answer.reason:
            self.cannot_folders(answer.reason, call.user, call.folders, answer.path, **answer.evidence)
            return answer.reason == 'call-timeout'
        try:
            looks = call.read(answer.code, answer.output)
        except NoEvidence as error:
            self.cannot_folders(error.reason, call.user, call.folders, **error.evidence)
            return False
        return self.take_looks(call.user, call.folders, looks, isinstance(call, ListCall))

    def take_looks(self, user, folders, looks, listed):
        self.looks.update({(user, folder): look for folder, look in looks.items()})
        if listed:
            cursor = next_cursor(folders, looks)
            self.progress.cursors.pop(user, None)
            if cursor:
                self.progress.cursors[user] = cursor
        for reason in UNFINISHED:
            some = [folder for folder in folders if looks[folder].reason == reason]
            if some:
                self.cannot_folders(reason, user, some)
        return any(look.reason == 'deadline' for look in looks.values())

    def look_as_own(self, user, folders, started):
        """The program's own user is looked at without a call, in v1's child. Its time counts in that of the calls.

        Returns whether there was no time left for it, and whether it came too late, as read_answer() does for a lane.
        """
        child, limit = self.watcher.child, CALLS_SECONDS - (self.monotonic() - started)
        roots = self.config['users'][user]
        if limit < CALL_NEEDS:
            self.cannot_folders('pass-deadline', user, folders)
            return True, False
        limit = min(limit, self.watcher.call_timeout)
        end = self.monotonic() + limit
        output = child(lambda: own_listing(roots, folders), limit)
        if output is not None:
            try:
                return False, self.take_looks(user, folders, ListCall(user, folders).read(0, output), True)
            except NoEvidence as error:
                self.cannot_folders(error.reason, user, folders, **error.evidence)
                return False, False
        if child.broke:
            self.watcher.say_failed(user, child.broke)
        reason = 'io-error' if child.broke else 'call-outstanding' if child.left is not None \
            else 'call-timeout' if self.monotonic() >= end else 'bad-output'
        self.cannot_folders(reason, user, folders)
        return False, reason == 'call-timeout'

    # ----------------------------------------------------------------------------------------------- the judging

    def judge(self, lines):
        """Fill ``self.events`` with what is new, and bring up to date what of the state no event speaks of."""
        watching, first = {}, False
        for line in lines:
            folders, too_deep = watched_folders(self.config['users'], line)
            for folder in folders:
                watching.setdefault((line.user, folder), []).append(line)
            for folder in too_deep:
                self.cannot('too-deep', line.user, folder, path=folder, task=line.tag, of=[line])
        self.reported = {}  # {ID of a line: the state of its newest marker event of this pass}
        for (user, folder), some in watching.items():
            look = self.looks.get((user, folder))
            if look is not None:
                self.judge_folder(user, folder, some, look)
                if look.reason in (None, MISSING):  # a folder that is not there was looked at too, and has no markers
                    appeared = self.judge_markers(user, folder, some, look)
                    first |= self.now_listed(folder, some)
                    self.judge_change(user, folder, some, look, appeared)
        # Several markers of one line may be new in one pass. The last file written is the newest one: a DONE that came
        # after its QUESTION was answered, say.
        self.events.sort(key=lambda event: event['evidence'].get('mtime_ns', -1)
                         if event['kind'] in MARKER_KINDS else -1)
        self.reported.update((event['evidence']['line'], event['evidence']['state']) for event in self.events
                             if event['kind'] in MARKER_KINDS and event['evidence']['change'] != 'removed')
        for line in lines:
            self.judge_age(line)
        if self.fresh:
            folders = {folder for _, folder in watching}
            for known in (self.progress.folders, self.missing, self.changed):
                for folder in set(known) - folders:
                    del known[folder]
            self.seen &= folders
        self.forget_conditions(self.looks, watching)
        if first:
            # What was there at the start is saved as that before its events are written. So after a stop between the
            # two it is still known which QUESTION is of an earlier round, and which came while no watcher ran.
            self.ledger.save()

    def judge_folder(self, user, folder, lines, look):
        """What could not be checked in it."""
        if look.reason == MISSING:
            return self.judge_missing(user, folder, lines)
        self.missing.pop(folder, None)
        self.seen.add(folder)
        if look.reason is not None:
            if look.reason not in UNFINISHED:  # these are said for the whole call
                self.cannot(look.reason, user, folder, path=folder, of=lines,
                            **({'errno': look.error} if look.error else {}))
            return None
        if look.limited:
            self.cannot('too-many-entries', user, folder, path=folder, of=lines, markers=len(look.markers))
        if look.odd:
            self.cannot('bad-name', user, folder, path=folder, of=lines, names=look.odd)
        for name, reason in look.faults.items():
            path = folder if name is None else folder + '/' + name
            self.cannot(reason, user, path, path=path, of=lines)

    def judge_missing(self, user, folder, lines):
        """A folder that a line declares may be made later. An absent fallback is ordinary."""
        declared = [line for line in lines if line.folder == folder]
        if not declared:
            return
        now = self.monotonic()
        # After a restart nobody knows how long it was missing. Its line's age stands for that, if it is not known to
        # have been there: or a program that restarts often would never say it.
        age = now - self.since[line_id(declared[0])]
        since = self.missing.setdefault(folder, now)
        if now - since >= MISSING_FOR or (folder not in self.seen and age >= MISSING_FOR):
            self.cannot('parent-missing', user, folder, path=folder, task=declared[0].tag, of=declared[:1])

    def record_of(self, line):
        return self.progress.line(line_id(line), self.clock())

    def judge_markers(self, user, folder, lines, look):
        """An event for each marker that is new, changed or gone, for the one line it belongs to. Was there any?"""
        appeared = False
        for name, marker in sorted(look.markers.items()):
            path, (line, match) = folder + '/' + name, line_of(lines, name)
            record, key = self.record_of(line), 'm|%s|%d|%d|%d' % ((folder + '/' + name,) + marker)
            others = [line_id(other) for other in lines if other is not line]
            known = record['paths'].get(path)
            if known and known['key'] == key or record['baselines'].get(path) == 'other|' + key:
                for other in others:  # its event is recorded, so one that came later need not tell it either
                    self.progress.told_elsewhere(other, path, key)
                continue
            self.others[user, key] = others  # if this line goes first, it is no news for them: once it is recorded
            if known:
                change = 'modified'
            elif folder not in record['listed'] or record['baselines'].get(path) == key:
                change = 'present-at-start'
                record['baselines'][path] = key
            else:
                change = 'new'
            self.marker_event(user, folder, name, line, match, key, change, {
                'mtime_ns': marker.mtime, 'size': marker.size,
                'inode': marker.inode if marker.inode < 2 ** 63 else str(marker.inode)})
            appeared = True
        if look.whole:
            for name in sorted({os.path.basename(path) for line in lines for one in ('paths', 'baselines')
                                for path in self.record_of(line)[one]
                                if os.path.dirname(path) == folder} - set(look.markers) - set(look.faults)):
                self.gone(user, folder, name, lines)
        return appeared

    def gone(self, user, folder, name, lines):
        path, (line, match) = folder + '/' + name, line_of(lines, name)
        for other in lines:
            known = self.record_of(other)['paths'].get(path)
            if known and other is line:
                self.marker_event(user, folder, name, line, match, 'gone|' + known['key'], 'removed', {})
            else:
                self.record_of(other)['paths'].pop(path, None)
                self.record_of(other)['baselines'].pop(path, None)

    def marker_event(self, user, folder, name, line, match, key, change, evidence):
        family = name.partition('-')[0]
        state = 'QUESTION' if family == 'QUESTIONS' else family
        terminal = change != 'removed' and not (state == 'QUESTION' and change == 'present-at-start')
        kind = 'MARKER'
        if folder != line.folder:
            there = self.looks.get((user, line.folder))
            if there and (there.reason == MISSING or there.reason is None and not there.limited
                          and name not in there.markers and name not in there.faults):
                kind = 'DONE-IN-WRONG-FOLDER'
        evidence = dict(evidence, line=line_id(line), state=state, change=change, terminal=terminal, tag_match=match)
        self.events.append(self.ledger.event(kind, key, lane=user, task=line.tag, path=folder + '/' + name,
                                             evidence=evidence))
        if change != 'removed':
            self.reported[line_id(line)] = state

    def now_listed(self, folder, lines):
        """From now on a marker in this folder is new to these lines. Was one of them there for the first time?"""
        first = False
        for line in lines:
            listed = self.record_of(line)['listed']
            if folder not in listed:
                listed.append(folder)
                first = True
        return first

    def has_marker(self, line):
        return line_id(line) in self.reported or self.record_of(line)['newest'] is not None

    def judge_change(self, user, folder, lines, look, appeared):
        """A folder that changed, with no marker within CHANGED_FOR, for a line that has no marker yet."""
        now, mono, known = int(self.clock()), self.monotonic(), self.progress.folders.get(folder)
        if look.mtime is None:
            return
        if known is None:
            self.progress.folders[folder] = {'mtime': look.mtime, 'changed': None}
            return
        waiting = [line for line in lines if not self.has_marker(line)]
        if known['mtime'] != look.mtime:
            known['mtime'] = look.mtime
            if known['changed'] is None:
                known['changed'], self.changed[folder] = now, mono
        if appeared or not waiting:
            known['changed'] = None
        if known['changed'] is None:
            self.changed.pop(folder, None)
            return
        # After a restart the wall clock says how long it was; one that was set back or on cannot make it more or less
        # than the whole time.
        since = self.changed.setdefault(folder, mono - min(max(now - known['changed'], 0), CHANGED_FOR))
        if mono - since >= CHANGED_FOR:
            self.condition('OUT-FOLDER-CHANGED', str(look.mtime), user, folder, of=waiting[:1], path=folder,
                           task=waiting[0].tag, evidence={'mtime_ns': look.mtime, 'minutes': CHANGED_FOR // 60})

    def judge_age(self, line):
        """The end of a line that grew too old, unless its newest marker is a QUESTION or a BLOCKED."""
        name, record, now = line_id(line), self.record_of(line), int(self.clock())
        record['first_seen'] = min(record['first_seen'], now)  # the clock was ahead then: its age counts from now on
        if not self.fresh:
            return  # how often it stands in a file is not known now, and that is the measure for opening it again
        newest = self.reported.get(name) or (record['newest'] or {}).get('state')
        if now - record['first_seen'] < self.config['ttl_hours'] * HOUR or newest in ('QUESTION', 'BLOCKED'):
            return
        counts = self.counts[name]
        key = compact(['watcher', 'WATCH-STALE', name, record['first_seen'], counts[FROM_REGISTER],
                       counts[FROM_MIGRATION]])
        evidence = {'line': name, 'copies_register': counts[FROM_REGISTER],
                    'copies_migration_list': counts[FROM_MIGRATION], 'hours': self.config['ttl_hours']}
        self.events.append(self.ledger.event('WATCH-STALE', key, lane=line.user, task=line.tag, path=line.folder,
                                             evidence=evidence))


# In the child of Patrol.look_as_own(): the walk and the answer of donewatch_list.py, step by step. This program is
# copied as one file, and the helper is another that root installs, so neither can use the code of the other. A test
# gives both the same trees and compares the bytes.

#: The longest word that an E line may have.
LONGEST_WORD = max(['output-full', *errno.errorcode.values()], key=len)


class OwnLate(Exception):
    """The time of own_listing() is over."""


class NoFolder(Exception):
    """A part of the path is a link (LINK) or something else that is no folder (NOTDIR)."""


def own_error(index, word):
    return b'E %d %s\n' % (index, word.encode('ascii'))


def own_listing(roots, folders):
    """The answer for ``folders`` of this program's own user. One that lies below none of ``roots`` is not looked at."""
    end = time.monotonic() + OWN_SECONDS

    def check():
        if time.monotonic() >= end:
            raise OwnLate
    last, answer, stopped = b'END %d\n' % len(folders), [], None
    # What must still fit after the folder at hand: END, and the longest E line of every folder after it.
    room = OWN_OUTPUT - len(last) - sum(len(own_error(index, LONGEST_WORD)) for index in range(len(folders)))
    for index, folder in enumerate(folders):
        room += len(own_error(index, LONGEST_WORD))
        lines = None
        if not stopped:
            try:
                lines = own_folder(index, folder, check) if root_below(roots, folder) else own_error(index, 'EPERM')
                if len(lines) > room:
                    lines, stopped = None, 'output-full'
            except OwnLate:
                stopped = 'deadline'
            except NoFolder as error:
                lines = own_error(index, str(error))
            except OSError as error:
                lines = own_error(index, errno.errorcode.get(error.errno, 'EIO'))
        if lines is None:
            lines = own_error(index, stopped)
        room -= len(lines)
        answer.append(lines)
    return b''.join(answer) + last


def own_folder(index, folder, check):
    """The lines of one folder. It is opened from / down, each part below the descriptor of the one before.

    So no link is followed anywhere, and the folders on the way need only be searchable. ``check`` raises OwnLate.
    """
    above = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    held, parts = [], folder[1:].split('/')
    try:
        check()
        held.append(os.open('/', above))
        for place, name in enumerate(parts, 1):
            check()
            try:
                fd = os.open(name, above if place < len(parts) else
                             os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=held[-1])
            except OSError as error:
                if error.errno not in NOT_A_FOLDER:
                    raise
                check()
                mode = os.stat(name, dir_fd=held[-1], follow_symlinks=False).st_mode
                raise NoFolder('LINK' if stat.S_ISLNK(mode) else 'NOTDIR')
            held.append(fd)
            os.close(held.pop(0))  # out of the list first, so that no number is closed twice
        lines = own_names(index, held[-1], check)
    except BaseException:
        close_all(held)  # what stopped the look is the answer, not a close that failed after it
        raise
    broken = close_all(held)
    if broken:
        raise broken
    return lines


def own_names(index, fd, check):
    """The F line and the M lines. The folder's own record is read first: a change during the look shows in the next."""
    check()
    own, read, odd, ended, markers = os.fstat(fd), 0, 0, 'whole', {}
    check()
    with os.scandir(fd) as entries:
        for entry in entries:
            check()
            if read == FOLDER_NAMES:
                ended = 'entries'
                break
            read += 1
            name = entry.name
            if not LISTED.fullmatch(name):
                odd += name.startswith(FAMILIES)
                continue
            if name in markers:
                continue
            if len(markers) == FOLDER_MARKERS:
                ended = 'markers'
                break
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            markers[name] = b'M %d %x %d %d %d %s\n' % (index, info.st_mode, info.st_ino, info.st_mtime_ns,
                                                        info.st_size, name.encode('ascii'))
    return b'F %d %x %d %d %d %d %d %s\n' % (index, own.st_mode, own.st_uid, own.st_ino, own.st_mtime_ns, read, odd,
                                             ended.encode('ascii')) + b''.join(markers.values())


# ------------------------------------------------------------------------------------------------------- CLI

def begin_register(watcher, command, interval, held):
    """What refuses register mode before a command does anything. The config, and the system, were judged already.

    For ``run`` it takes the run lock, and returns the Patrol with the seconds until its first pass is due.
    """
    check_no_left_over(watcher.path(STATE_NAME))
    if command != 'run':
        return None
    interval = REGISTER_INTERVAL if interval is None else interval
    if not INTERVAL_FLOOR <= interval <= REGISTER_INTERVAL_MAX:
        raise Refused('with a register the interval must be from %d to %d seconds'
                      % (INTERVAL_FLOOR, REGISTER_INTERVAL_MAX))
    held.enter_context(watcher.run_lock())
    patrol = Patrol(watcher, interval)
    return patrol, patrol.start()


def register_command(watcher, args):
    """``add``, ``list``, ``remove`` or ``emit`` in register mode: its exit code. What is refused is one sentence."""
    config = watcher.config
    if args.command == 'emit':
        return emit_command(watcher, args.source)
    if args.command == 'remove':
        return remove_command(watcher, args.id)
    if args.command == 'add':
        for option, given in (('--blocked', args.blocked), ('--ttl-hours', args.ttl_hours is not None)):
            if given:
                raise Refused('%s is not used with a register: every BLOCKED and QUESTION name is watched, and the '
                              'config gives ttl_hours' % option)
        print('added %s' % add_line(config, args.user, args.dir, args.done))
        return 0
    readings, dropped = read_lines(config), {}
    journal = Journal(watcher.home)
    if journal.exist():  # list makes no file, not even the lock's
        with journal.lock(shared=True), journal.files() as files:
            dropped = dropped_lines(journal, files, watcher.clock())[0]
    counts = counts_of(readings)
    lines = [line for line in merged(readings)
             if line_id(line) not in dropped or higher(counts[line_id(line)], dropped[line_id(line)])]
    admitted, refused = admit(lines, config)
    for line in admitted:
        print('%s %s %s' % (line_id(line), line_text(line), line.source))
    print('not shown by this version: the age of a line, its newest event, and why it is kept')
    for one in [bad for part in readings for bad in part.refused] + refused:
        print('donewatch: not watched: %s line %d %s: %s' % (one.source, one.number, one.reason, one.shown),
              file=sys.stderr)
    for one in [name for part in readings for name in part.counted]:
        print('donewatch: %s line %d: %s was counted to %s and gives no line; if it is a task of its own, add it'
              % (one.source, one.number, one.shown, one.tag), file=sys.stderr)
    for source, part in zip((FROM_REGISTER, FROM_MIGRATION), readings):
        if part.unfinished:
            print('donewatch: the last line of the %s has no newline yet and was not read' % source, file=sys.stderr)
    return 0


def say_damage(damage):
    if damage:
        print('donewatch: %d damaged lines of the events files were passed over, the first at %s'
              % (damage.count, damage.first), file=sys.stderr)


def not_written(error):
    """What stops ``emit``, ``remove`` or ``run`` when nothing is wrong with what it was given: its exit code."""
    if isinstance(error, EventsFull):
        print('donewatch: %s' % error, file=sys.stderr)
        return 7
    if isinstance(error, Refused):
        print('donewatch: refused to start: %s' % error, file=sys.stderr)
        return 2
    print('donewatch: nothing was written: %s' % diagnosis(error), file=sys.stderr)
    return 1


def emit_command(watcher, source):
    raw = sys.stdin.buffer.read(REPORT_MAX_BYTES + 1) if sys.stdin else b''
    event = read_report(raw, source, watcher.clock())  # a refusal here is one of the object: exit code 3
    try:
        word, damage, saved = emit(watcher.home, watcher.clock, event)
    except (Refused, OSError) as error:
        return not_written(error)
    print(word)
    say_damage(damage)
    if not saved:
        print('donewatch: the memory of emit was not saved; the next emit reads the events again', file=sys.stderr)
    return 0


def remove_command(watcher, name):
    try:
        damage = remove_line(watcher.config, watcher.home, watcher.clock, name)
    except (EventsFull, OSError) as error:
        return not_written(error)
    print('removed %s' % name)
    say_damage(damage)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Reference DONE watch (a program to copy and run as the PM).')
    parser.add_argument('--config', required=True,
                        help='a JSON file, mode 600, in a folder only you can write: users and limits')
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add', help='watch one folder for a DONE marker and up to %d siblings' % MAX_SIBLINGS)
    add.add_argument('--user', required=True)
    add.add_argument('--dir', required=True)
    add.add_argument('--done', required=True)
    add.add_argument('--blocked', action='append', default=[])
    add.add_argument('--ttl-hours', type=int, help='1 to 168; %d if it is not given' % TTL_DEFAULT_HOURS)
    sub.add_parser('list', help='one line per watch')
    remove = sub.add_parser('remove')
    remove.add_argument('id')
    emit = sub.add_parser('emit', help='register mode: write one report, a JSON object on stdin, to the events file')
    emit.add_argument('--source', required=True, choices=('lane-check',))
    run = sub.add_parser('run', help='one pass every --interval seconds (%d to %d)' % (INTERVAL_FLOOR, INTERVAL_MAX))
    run.add_argument('--once', action='store_true')
    run.add_argument('--interval', type=int, help='%d if it is not given; with a register %d, and at most %d'
                     % (DEFAULT_INTERVAL, REGISTER_INTERVAL, REGISTER_INTERVAL_MAX))
    args = parser.parse_args(argv)
    with contextlib.ExitStack() as held:  # the run lock, until the program ends, however it ends
        try:
            watcher = Watcher(args.config)
            watcher.child.alone = True  # this program has one thread; with another one it could not hold a signal back
            registered = 'register' in watcher.config
            if registered:
                patrol = begin_register(watcher, args.command, getattr(args, 'interval', None), held)
            elif args.command == 'emit':
                raise Refused('emit needs register mode, and the config names no register')
            elif args.command == 'run':
                args.interval = DEFAULT_INTERVAL if args.interval is None else args.interval
                if args.interval > INTERVAL_MAX:
                    raise Refused('the interval must be at most %d seconds' % INTERVAL_MAX)
                held.enter_context(watcher.run_lock())
            caps = args.command in ('run', 'add')  # list and remove work on a state over a lowered cap
            if not registered:
                watcher.watches(caps)  # a state outside the model or over a cap refuses to start
        except Refused as error:
            print('donewatch: refused to start: %s' % error, file=sys.stderr)
            return 2
        except FileNotFoundError:
            print('donewatch: refused to start: the config file cannot be read', file=sys.stderr)
            return 2
        if args.command == 'run' and registered:
            try:
                return patrol[0].run(patrol[1], args.once)
            except EventsFull as error:  # nothing was lost: the next run sees the same files, and reports them
                patrol[0].say('STOPPED %s' % error)
                return 7
        if args.command == 'run':  # it has started: whatever breaks from here on is no refusal to start
            interval = effective_interval(args.interval)
            while True:
                counts = watcher.run_pass()
                if args.once:
                    return 4 if counts is None else 0
                time.sleep(interval)
    try:
        if registered:
            return register_command(watcher, args)
        elif args.command == 'add':
            ttl = TTL_DEFAULT_HOURS if args.ttl_hours is None else args.ttl_hours
            print('added %s' % watcher.add(args.user, args.dir, args.done, args.blocked, ttl))
        elif args.command == 'list':
            for w in watcher.watches(caps):
                print('%s %s %s ttl=%dh %s %s' % (w['id'], w['user'], stamp(w['registered_at']), w['ttl'] // 3600,
                                                  w['dir'], ' '.join([w['done']] + w['blocked'])))
        else:
            watcher.remove(args.id if WATCH_ID.fullmatch(args.id) else 'none')
            print('removed %s' % args.id)
    except Refused as error:
        print('donewatch: refused: %s' % error, file=sys.stderr)
        return 3
    return 0


def program():
    """main(), but an error that nobody expected is one short line, and not a trace of any length."""
    try:
        return main()
    except (Exception, MaskLost) as error:
        print('donewatch: stopped by an unexpected error: %s' % diagnosis(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(program())
