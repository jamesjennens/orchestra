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
import collections
import contextlib
import errno
import hashlib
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

USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}', re.ASCII)
SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
DONE = re.compile(r'DONE-[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
SIBLING = re.compile(r'(?:BLOCKED|QUESTION|QUESTIONS)-[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
#: A name in the migration list. A sibling may carry more than its tag, so it is longer, as in donewatch_list.py.
LISTED = re.compile(r'(DONE|BLOCKED|QUESTION|QUESTIONS)-([A-Za-z0-9][A-Za-z0-9._-]{0,95})', re.ASCII)
WATCH_ID = re.compile(r'w-[0-9a-f]{12}', re.ASCII)
RECORD = re.compile(rb'([0-9a-f]{1,8}) ([0-9]{1,19}) (/.*)')
#: What the two fields of a record may hold; anything else did not come from a working stat.
MTIME_MAX = 2 ** 63 - 1
MODE_MAX = 0o177777
FILE_TYPES = {stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFIFO, stat.S_IFSOCK, stat.S_IFCHR, stat.S_IFBLK}


class Refused(Exception):
    """The program will not start, or will not add a watch: the sentence says why."""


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


def read_json(path, what):
    fd = open_private(path, what=what)
    with os.fdopen(fd, 'rb') as handle:
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise Refused('%s is too large' % what)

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
def file_lock(path, blocking=True, busy='another donewatch holds the lock'):
    fd = open_private(path, os.O_RDWR, what='the lock file', create=True)
    try:
        fcntl = _fcntl()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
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
#: ID; and whether its last line has no newline yet, and so was left for the next reading.
Reading = collections.namedtuple('Reading', 'lines refused copies unfinished')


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


def reading(source, found, refused, unfinished):
    """A Reading from ``found``, all Lines in the order of the file, and ``refused``, all ``(number, reason, raw)``."""
    lines, copies, texts = {}, collections.Counter(), {}
    for line in found:
        lines.setdefault(line_id(line), line)
        copies[line_id(line)] += 1
    for number, reason, raw in refused:
        texts.setdefault(raw, refuse_line(source, number, reason, raw))
    return Reading(list(lines.values()), list(texts.values()), dict(copies), unfinished)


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


def belongs(tags, family, rest):
    """Is a listed name, given by the two groups of LISTED, one of a task of ``tags``? By line_of(), or by its tag."""
    return listed_tag(family, rest) in tags or any(
        rest[:end] in tags for end in range(1, len(rest) + 1) if rest[end:end + 1] in ('', '.', '-'))


def parse_markers(raw, seen, rows, users):
    """The Reading of a marker list, one marker path on each line; ``seen`` and ``rows`` are the two files beside it.

    A name belongs to a task, not to a folder. Each DONE gives a line, unless it is seen: then its task has ended. Any
    other name gives one too, unless it belongs to a DONE of its folder, seen or not, or to a line that is made already.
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
    found = []
    for (user, folder), names in folders.items():
        texts = {}
        for entry in names:
            texts.setdefault(entry[1], []).append(entry)
        chosen = [entry for entry in names if entry[2] == 'DONE']
        tags = ended.get(folder, set()) | {entry[3] for entry in chosen}

        def rank(entry):
            """A shorter tag first, for what a longer one adds to it is no task; one that is no tag comes last."""
            tag = listed_tag(*entry[2:])
            return not SEGMENT.fullmatch(tag), len(tag), entry[2] != 'BLOCKED', entry[0]
        for entry in sorted((same[0] for same in texts.values() if same[0][2] != 'DONE'), key=rank):
            if not belongs(tags, *entry[2:]):
                chosen += texts[entry[1]]
                if not rank(entry)[0]:
                    tags.add(listed_tag(*entry[2:]))
        for number, text, family, tag in chosen:
            tag = listed_tag(family, tag)
            if SEGMENT.fullmatch(tag):
                found.append(Line(user, folder, tag, FROM_MIGRATION, number))
            else:
                refused.append((number, 'bad-tag', text))
    found.sort(key=lambda line: line.number)
    return reading(FROM_MIGRATION, found, sorted(refused), unfinished)


def read_lines(config):
    """The Readings of the files that the config names: the register, then the migration list."""
    readings = [parse_register(read_listed(config['register'], 'the register'), config['users'])]
    if config['marker_list']:
        listed, seen, rows = (read_listed(config[field], 'the file of %s' % field) for field in MIGRATION_FIELDS)
        readings.append(parse_markers(listed, seen, rows, config['users']))
    return readings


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
        written = os.write(fd, data)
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
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=dict(ENV), preexec_fn=None if before is None else lambda: unblock(before))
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


# ------------------------------------------------------------------------------------------------------- CLI

NOT_YET = '%s is not part of register mode yet: this version checks the register, adds to it and lists it'


def begin_register(watcher, command):
    """What refuses register mode before a command does anything. The config, and the system, were judged already."""
    check_no_left_over(watcher.path(STATE_NAME))
    if command == 'run':
        raise Refused(NOT_YET % command)


def register_command(config, args):
    """``add``, ``list`` or ``remove`` in register mode; what is refused is one sentence."""
    if args.command == 'remove':
        raise Refused(NOT_YET % args.command)
    if args.command == 'add':
        for option, given in (('--blocked', args.blocked), ('--ttl-hours', args.ttl_hours is not None)):
            if given:
                raise Refused('%s is not used with a register: every BLOCKED and QUESTION name is watched, and the '
                              'config gives ttl_hours' % option)
        print('added %s' % add_line(config, args.user, args.dir, args.done))
        return
    readings = read_lines(config)
    admitted, refused = admit(merged(readings), config)
    for line in admitted:
        print('%s %s %s' % (line_id(line), line_text(line), line.source))
    print('not shown by this version: the age of a line, its newest event, and why it is kept')
    for one in [bad for part in readings for bad in part.refused] + refused:
        print('donewatch: not watched: %s line %d %s: %s' % (one.source, one.number, one.reason, one.shown),
              file=sys.stderr)
    for source, part in zip((FROM_REGISTER, FROM_MIGRATION), readings):
        if part.unfinished:
            print('donewatch: the last line of the %s has no newline yet and was not read' % source, file=sys.stderr)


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
    run = sub.add_parser('run', help='one pass every --interval seconds (%d to %d)' % (INTERVAL_FLOOR, INTERVAL_MAX))
    run.add_argument('--once', action='store_true')
    run.add_argument('--interval', type=int, default=DEFAULT_INTERVAL)
    args = parser.parse_args(argv)
    with contextlib.ExitStack() as held:  # the run lock, until the program ends, however it ends
        try:
            watcher = Watcher(args.config)
            watcher.child.alone = True  # this program has one thread; with another one it could not hold a signal back
            registered = 'register' in watcher.config
            if registered:
                begin_register(watcher, args.command)  # it lets no run past
            elif args.command == 'run':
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
        if args.command == 'run':  # it has started: whatever breaks from here on is no refusal to start
            interval = effective_interval(args.interval)
            while True:
                counts = watcher.run_pass()
                if args.once:
                    return 4 if counts is None else 0
                time.sleep(interval)
    try:
        if registered:
            register_command(watcher.config, args)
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
