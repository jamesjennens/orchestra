#!/usr/bin/env python3
"""Reference DONE watch (kittrial-5bb.754): a program the host runs, not a service the kit runs.

A PM registers the marker files a lane will write when it finishes (``DONE-<tag>``) or is blocked
(``BLOCKED-<tag>.md``, ``QUESTION-<tag>``...), and this program reports each one once, when it appears. The lanes
run as other Unix users, so it looks with exactly ONE privileged call per lane user per pass, for any number of
markers::

    sudo -n -u USER -- /usr/bin/stat --printf='%f %Y %n\\n' -- ROOT DIRS... MARKERS...

``stat`` without ``-L`` only lstats: it follows no link in the final component, opens no file, runs nothing and
writes nothing. A watch that fired, went stale (by this program's own clock) or found the wrong kind of file is
pruned in the same pass. Hard caps refuse a new watch with a sentence; nothing is ever dropped silently. Each pass
writes one line, plus one per fired or pruned watch, to stdout and to a bounded log beside the config: never to
syslog or journald.

No shell is built: every call is an argument list with ``shell=False``, and every path matches a closed pattern
under the roots the config names for that user. Nothing here imports a POSIX-only module at module level.
"""
import argparse
import contextlib
import errno
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time

#: The interval between passes has a floor, as the nudge supervisor's POLL_FLOOR does; each pass costs calls.
INTERVAL_FLOOR = 60
DEFAULT_INTERVAL = 300
#: What the config may lower; it may never raise one above its ceiling.
DEFAULTS = {'watches': 100, 'markers': 400, 'users': 8, 'arg_bytes': 32768}
CEILINGS = {'watches': 250, 'markers': 1000, 'users': 16, 'arg_bytes': 32768}
MAX_SIBLINGS = 3
TTL_DEFAULT_HOURS, TTL_MIN_HOURS, TTL_MAX_HOURS = 24, 1, 168
LOG_MAX_BYTES = 256 * 1024
CALL_TIMEOUT = 15
OUTPUT_LIMIT = 256 * 1024
ROOT_MAX_BYTES = 256
MAX_SEGMENTS = 3
PRINTF = '--printf=%f %Y %n\\n'
ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}

CONFIG_FIELDS = {'sudo', 'stat', 'users', 'limits'}
STATE_NAME, LOG_NAME, LOCK_NAME, RUN_LOCK_NAME = ('donewatch.state.json', 'donewatch.log', 'donewatch.lock',
                                                 'donewatch.run.lock')

USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}', re.ASCII)
SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
DONE = re.compile(r'DONE-[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
SIBLING = re.compile(r'(?:BLOCKED|QUESTION|QUESTIONS)-[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
WATCH_ID = re.compile(r'w-[0-9a-f]{12}', re.ASCII)


class Refused(Exception):
    """The program will not start, or will not add a watch: the sentence says why."""


def effective_interval(seconds):
    return max(INTERVAL_FLOOR, int(seconds))


def closed_path(path):
    """True for an absolute path whose every component is a closed segment: no shell, glob, space or ``..``."""
    if not isinstance(path, str) or not path.startswith('/') or len(path.encode('utf-8')) > ROOT_MAX_BYTES * 2:
        return False
    parts = path[1:].split('/')
    return all(SEGMENT.fullmatch(part) for part in parts)


def stamp(now):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))


# ----------------------------------------------------------------------------------------------- private files

def open_private(path, flags=os.O_RDONLY, what='the config file', create=False):
    """Open one of this program's own files without following a link; judge it by fstat of the SAME descriptor."""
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
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_json(path, what):
    fd = open_private(path, what=what)
    with os.fdopen(fd, 'rb') as handle:
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise Refused('%s is too large' % what)
    try:
        return json.loads(raw.decode('utf-8'))
    except ValueError:
        raise Refused('%s is not valid JSON' % what)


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
    unknown = sorted(set(document) - CONFIG_FIELDS)
    if unknown:
        raise Refused('the config has an unknown field: %s' % ', '.join(unknown[:3]))
    for key in ('sudo', 'stat'):
        if not closed_path(document.get(key)):
            raise Refused('the config needs %s as an absolute path' % key)
    limits = dict(DEFAULTS)
    given = document.get('limits', {})
    if not isinstance(given, dict):
        raise Refused('the config limits must be an object')
    for key, value in given.items():
        if key not in CEILINGS:
            raise Refused('the config limits have an unknown field: %s' % (key if USER.fullmatch(key) else '?'))
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= CEILINGS[key]:
            raise Refused('the limit %s must be a whole number from 1 to %d (its ceiling)' % (key, CEILINGS[key]))
        limits[key] = value
    users = document.get('users')
    if not isinstance(users, dict) or not users:
        raise Refused('the config needs users: each lane user with its roots')
    if len(users) > limits['users']:
        raise Refused('the config names %d lane users; the cap is %d' % (len(users), limits['users']))
    for user, roots in users.items():
        if not USER.fullmatch(user):
            raise Refused('a lane user name in the config is not a plain user name')
        if not isinstance(roots, list) or not roots:
            raise Refused('lane user %s needs a list of roots' % user)
        for root in roots:
            if not closed_path(root) or len(root.encode('utf-8')) > ROOT_MAX_BYTES:
                raise Refused('a root of lane user %s is not an absolute plain path of at most %d bytes'
                              % (user, ROOT_MAX_BYTES))
    return {'sudo': document['sudo'], 'stat': document['stat'], 'users': users, 'limits': limits}


# ---------------------------------------------------------------------------------------------------- calls

class Call:
    def __init__(self, user, argv, roots, privileged):
        self.user, self.argv, self.roots, self.privileged = user, argv, roots, privileged


def _own_user():
    try:
        import pwd  # lazily: not a module-level import
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, AttributeError):
        return None


class Watcher:
    def __init__(self, config_path, clock=time.time, monotonic=time.monotonic, out=None, own_user=None,
                 call_timeout=CALL_TIMEOUT):
        self.config = load_config(config_path)
        self.home = os.path.dirname(os.path.abspath(config_path))
        self.clock, self.monotonic = clock, monotonic
        self.out = out or (lambda line: print(line, flush=True))
        self.own_user = own_user if own_user is not None else _own_user()
        self.call_timeout = call_timeout

    def path(self, name):
        return os.path.join(self.home, name)

    # ------------------------------------------------------------------------------------------ the watch model

    def root_of(self, user, folder):
        """The configured root ``folder`` lies 1 to 3 plain segments below, or a refusal."""
        if user not in self.config['users']:
            raise Refused('%s is not a configured lane user' % (user if USER.fullmatch(user or '') else 'that'))
        if not closed_path(folder):
            raise Refused('the folder is not an absolute plain path (letters, digits, . _ - only; no ..)')
        for root in self.config['users'][user]:
            if folder.startswith(root + '/'):
                segments = folder[len(root) + 1:].split('/')
                if 1 <= len(segments) <= MAX_SEGMENTS and all(SEGMENT.fullmatch(s) for s in segments):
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
        if not isinstance(watch['registered_at'], (int, float)) or isinstance(watch['registered_at'], bool):
            raise Refused('the registration time is not a number')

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

    def load_state(self):
        """The watches, each checked against the closed model and the caps; an absent state is no watches."""
        try:
            document = read_json(self.path(STATE_NAME), 'the state file')
        except FileNotFoundError:
            return []
        if not isinstance(document, dict) or not isinstance(document.get('watches'), list):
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
                json.dump({'schema': 1, 'watches': watches}, handle, indent=1, sort_keys=True)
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

    def watches(self):
        with self.state_lock():
            return self.load_state()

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
            watches = self.load_state()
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
        """ONE call per lane user that has watches: the user's roots (sentinels), the directories, the markers."""
        by_user = {}
        for watch in watches:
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
            privileged = user != self.own_user
            prefix = [self.config['sudo'], '-n', '-u', user, '--'] if privileged else []
            calls.append(Call(user, prefix + [self.config['stat'], PRINTF, '--'] + ordered, roots, privileged))
        return calls

    def call(self, call):
        """``{path: (mode, mtime)}`` from one call, or None when the call is not evidence."""
        asked = set(call.argv[call.argv.index(PRINTF) + 2:])
        try:
            done = subprocess.run(call.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=dict(ENV), timeout=self.call_timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode not in (0, 1) or len(done.stdout) > OUTPUT_LIMIT:
            return None
        seen = {}
        for line in done.stdout.decode('utf-8', 'replace').splitlines():
            parts = line.split(' ', 2)
            if len(parts) != 3 or parts[2] not in asked:
                continue
            try:
                seen[parts[2]] = (int(parts[0], 16), int(parts[1]))
            except ValueError:
                continue
        # A refused sudo exits 1 like a missing path does: only the roots' own lines prove the call ran.
        if not all(root in seen and stat.S_ISDIR(seen[root][0]) for root in call.roots):
            return None
        return seen

    def judge(self, watch, seen, now):
        """``('fired', [(kind, path, mtime)])``, ``('refused', reason)``, ``('stale', None)`` or ``(None, None)``."""
        if seen is not None:
            root = self.root_of(watch['user'], watch['dir'])
            for directory in self.chain(root, watch['dir']):
                if directory in seen and not stat.S_ISDIR(seen[directory][0]):
                    return 'refused', 'refused-not-directory'
            fired = []
            for kind, name in [('done', watch['done'])] + [('blocked', n) for n in watch['blocked']]:
                path = watch['dir'] + '/' + name
                if path in seen:
                    if not stat.S_ISREG(seen[path][0]):
                        return 'refused', 'refused-not-regular'
                    fired.append((kind, path, seen[path][1]))
            if fired:
                return 'fired', fired
        if now - watch['registered_at'] >= watch['ttl']:
            return 'stale', None
        return None, None

    def run_pass(self):
        """One pass; returns its counts. Lines first, then the pruned state is saved."""
        started, now = self.monotonic(), self.clock()
        when = stamp(now)
        try:
            with self.state_lock():
                watches = self.load_state()
        except Refused as error:
            self.say('%s donewatch pass ABORTED state: %s' % (when, error))
            return None
        calls = self.plan_calls(watches)
        users = len({w['user'] for w in watches})
        counts = {'watches': len(watches), 'users': users, 'calls': 0, 'sudo': 0, 'fired': 0, 'stale': 0,
                  'refused': 0, 'errors': 0}
        results = {}
        for call in calls:
            if counts['calls'] >= users:
                self.say('%s donewatch pass ABORTED calls-guard calls=%d users=%d' % (when, counts['calls'] + 1, users))
                return None
            counts['calls'] += 1
            counts['sudo'] += 1 if call.privileged else 0
            seen = self.call(call)
            if seen is None:
                counts['errors'] += 1
            results[call.user] = seen
        pruned, lines = set(), []
        for watch in watches:
            verdict, detail = self.judge(watch, results.get(watch['user']), now)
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
        if pruned:
            with self.state_lock():
                current = self.load_state()
                self.save_state([w for w in current if w['id'] not in pruned])
        counts['elapsed'] = self.monotonic() - started
        self.say('%s donewatch pass watches=%d users=%d calls=%d sudo=%d fired=%d stale=%d refused=%d errors=%d '
                 'elapsed=%.2fs' % (when, counts['watches'], counts['users'], counts['calls'], counts['sudo'],
                                    counts['fired'], counts['stale'], counts['refused'], counts['errors'],
                                    counts['elapsed']))
        return counts

    # ----------------------------------------------------------------------------------------------- output

    def say(self, line):
        self.out(line)
        try:
            self.append_log(line + '\n')
        except (Refused, OSError):
            self.out('%s donewatch LOG-UNWRITABLE %s' % (stamp(self.clock()), self.path(LOG_NAME)))

    def append_log(self, text):
        data = text.encode('utf-8')
        log = self.path(LOG_NAME)
        with self.state_lock():
            try:
                size = os.lstat(log).st_size
            except FileNotFoundError:
                size = 0
            if size and size + len(data) > LOG_MAX_BYTES:
                os.replace(log, log + '.1')  # rename never follows a link; at most two files of the cap each
            fd = open_private(log, os.O_WRONLY | os.O_APPEND, what='the log file', create=True)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)


# ------------------------------------------------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(description='Reference DONE watch (a program to copy and run as the PM).')
    parser.add_argument('--config', required=True, help='a JSON file, mode 600: sudo, stat, users and limits')
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add', help='watch one folder for a DONE marker and up to %d siblings' % MAX_SIBLINGS)
    add.add_argument('--user', required=True)
    add.add_argument('--dir', required=True)
    add.add_argument('--done', required=True)
    add.add_argument('--blocked', action='append', default=[])
    add.add_argument('--ttl-hours', type=int, default=TTL_DEFAULT_HOURS)
    sub.add_parser('list', help='one line per watch')
    remove = sub.add_parser('remove')
    remove.add_argument('id')
    run = sub.add_parser('run', help='one pass every --interval seconds (at least %d)' % INTERVAL_FLOOR)
    run.add_argument('--once', action='store_true')
    run.add_argument('--interval', type=int, default=DEFAULT_INTERVAL)
    args = parser.parse_args(argv)
    try:
        watcher = Watcher(args.config)
        if args.command == 'run':
            with watcher.run_lock():
                watcher.watches()  # a state outside the model or over a cap refuses to start
                interval = effective_interval(args.interval)
                while True:
                    watcher.run_pass()
                    if args.once:
                        return 0
                    time.sleep(interval)
        watcher.watches()
    except Refused as error:
        print('donewatch: refused to start: %s' % error, file=sys.stderr)
        return 2
    except FileNotFoundError:
        print('donewatch: refused to start: the config file cannot be read', file=sys.stderr)
        return 2
    try:
        if args.command == 'add':
            print('added %s' % watcher.add(args.user, args.dir, args.done, args.blocked, args.ttl_hours))
        elif args.command == 'list':
            for w in watcher.watches():
                print('%s %s %s ttl=%dh %s %s' % (w['id'], w['user'], stamp(w['registered_at']), w['ttl'] // 3600,
                                                  w['dir'], ' '.join([w['done']] + w['blocked'])))
        else:
            watcher.remove(args.id if WATCH_ID.fullmatch(args.id) else 'none')
            print('removed %s' % args.id)
    except Refused as error:
        print('donewatch: refused: %s' % error, file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
