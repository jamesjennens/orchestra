"""The two doors of the lane programs: one way to open a file, one way to run a command (kittrial-libn).

A library with no command line. Every register, launcher, script, prompt and login.defs the lane programs
read goes through ``read_file``, and every ``sudo`` or ``tmux`` command through ``call``. Reads of /proc do
not. The kit has the same open in regular_file.py; it is not imported, because these programs are copied
out of the kit and run with ``python3 -I``.

Every folder from ``/`` down to the file is opened one step at a time, without following a link. Each must
belong to root or to the owner and must not be writable by its group or others, so nobody else can swap a
file after it was checked. Nothing here imports a POSIX-only module at module level.
"""
import errno
import os
import selectors
import signal
import stat
import subprocess
import threading
import time

#: The most that is read of any file. A larger one is refused, never judged by its first part.
LIMIT = 256 * 1024
#: The most names of one folder. A folder with more is refused, never judged by some of them.
ENTRIES = 500
OTHERS_WRITE = 0o022


class Refused(Exception):
    """A file was not read. ``reason`` is one word of a closed set, ``path`` the file it is about.

    symlink, not-regular, not-directory, no-permission, unsafe-folder, unsafe-file, file-too-large,
    no-such-file, parent-missing, bad-name, too-many-entries, io-error (with ``detail``, the errno name)."""

    def __init__(self, reason, path, detail=''):
        Exception.__init__(self, '%s: %s%s' % (path, reason, ' (%s)' % detail if detail else ''))
        self.reason, self.path, self.detail = reason, path, detail


def owner_of(path, info):
    """The uid a file belongs to. The tests hand in another function, so that no test needs another account."""
    return info.st_uid


def plain_path(path):
    """Is it absolute and already in its plain form: no ``.``, ``..`` or empty part, and not ``/`` itself?"""
    return path.startswith('/') and '\0' not in path and not {'', '.', '..'} & set(path[1:].split('/'))


def _reason(error, path, absent):
    if error.errno == errno.ENOENT:
        return Refused(absent, path)
    if error.errno in (errno.EACCES, errno.EPERM):
        return Refused('no-permission', path)
    if error.errno == errno.ELOOP:
        return Refused('symlink', path)
    if error.errno in (errno.ENXIO, errno.ENODEV):             # a socket, or a device nobody serves
        return Refused('not-regular', path)
    if error.errno == errno.ENOTDIR:
        return Refused('not-directory', path)
    return Refused('io-error', path, errno.errorcode.get(error.errno, str(error.errno)))


def _check_folder(fd, path, owner, whose):
    info = os.fstat(fd)
    if whose(path, info) not in (0, owner) or stat.S_IMODE(info.st_mode) & OTHERS_WRITE:
        raise Refused('unsafe-folder', path)


def open_folder(path, owner, start='/', owner_of=owner_of):
    """An open descriptor of the folder ``path``, reached step by step from ``start``; the caller closes it."""
    if path != start and not (plain_path(path) and path.startswith(start.rstrip('/') + '/')):
        raise Refused('bad-name', path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    here = start
    try:
        fd = os.open(start, flags)
    except OSError as error:
        raise _reason(error, here, 'parent-missing') from None
    try:
        _check_folder(fd, here, owner, owner_of)
        for part in [part for part in path[len(start):].split('/') if part]:
            here = here.rstrip('/') + '/' + part
            try:
                below = os.open(part, flags, dir_fd=fd)
            except OSError as error:
                if error.errno == errno.ENOTDIR and _is_link(part, fd):     # what O_DIRECTORY says of a link
                    raise Refused('symlink', here) from None
                raise _reason(error, here, 'parent-missing') from None
            os.close(fd)
            fd = below
            _check_folder(fd, here, owner, owner_of)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _is_link(name, folder):
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _split(path):
    if not plain_path(path):
        raise Refused('bad-name', path)
    folder, _, name = path.rpartition('/')
    return folder or '/', name


def look(path, owner, start='/', owner_of=owner_of):
    """The lstat of ``path``, which is not opened. The folders above it are judged as for ``read_file``."""
    folder, name = _split(path)
    fd = open_folder(folder, owner, start, owner_of)
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except OSError as error:
        raise _reason(error, path, 'no-such-file') from None
    finally:
        os.close(fd)


def safe_file(path, info, owners, owner_of=owner_of):
    """Does the file belong to one of ``owners``, and can nobody else write it? ``info`` is its lstat or fstat."""
    return owner_of(path, info) in owners and not stat.S_IMODE(info.st_mode) & OTHERS_WRITE


def read_file(path, owner, start='/', limit=LIMIT, file_owners=None, owner_of=owner_of):
    """The bytes of one regular file, or ``Refused``.

    With ``file_owners`` the file itself must belong to one of these uids too, and must not be writable by
    its group or others. A FIFO opens at once (O_NONBLOCK) and is then refused by fstat."""
    folder, name = _split(path)
    above = open_folder(folder, owner, start, owner_of)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=above)
    except OSError as error:
        raise _reason(error, path, 'no-such-file') from None
    finally:
        os.close(above)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused('not-regular', path)
        if file_owners is not None and not safe_file(path, info, file_owners, owner_of):
            raise Refused('unsafe-file', path)
        pieces, left = [], limit + 1
        while left:
            piece = os.read(fd, left)
            if not piece:
                break
            pieces.append(piece)
            left -= len(piece)
        if not left:
            raise Refused('file-too-large', path)
        return b''.join(pieces)
    except OSError as error:
        raise _reason(error, path, 'no-such-file') from None
    finally:
        os.close(fd)


def list_folder(path, owner, start='/', limit=ENTRIES, owner_of=owner_of):
    """The names in one folder, sorted, or ``Refused``. The folder and those above it are judged as ever."""
    fd = open_folder(path, owner, start, owner_of)
    try:
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if len(names) == limit:
                    raise Refused('too-many-entries', path)
                names.append(entry.name)
        return sorted(names)
    except OSError as error:
        raise _reason(error, path, 'parent-missing') from None
    finally:
        os.close(fd)


# ------------------------------------------------------------------------------------------- commands

#: What a command gets when the caller names no environment: TMUX and TMUX_TMPDIR are not in it.
ENVIRONMENT = {'LC_ALL': 'C', 'PATH': '/usr/bin:/bin'}
DEADLINE = 10.0
OUT_LIMIT = 64 * 1024
ERR_LIMIT = 4 * 1024
#: The starts (``_Start``) that were not over, or whose child was still there, when ``call`` came back. They
#: are looked at again, never waited for.
_left = []


class Answer:
    """How one command ended. ``reason`` is None, ``call-timeout``, ``bad-output`` or ``route-failed``; with a
    reason there is no output and no exit code, so nothing of a broken answer can be used by mistake."""

    def __init__(self, reason=None, code=None, out=b'', err=b''):
        self.reason, self.code, self.out, self.err = reason, code, out, err


def _end(child, kill):
    """Kill our own child and close its pipes, without waiting for it."""
    if child.poll() is None:
        try:
            kill(child.pid, signal.SIGKILL)
        except OSError:
            pass                                               # it is root's by now; it ends when it ends
    child.stdout.close()
    child.stderr.close()


class _Start:
    """The start of one command, in a thread of its own, so that a start that hangs can be left behind.

    A child that comes after ``within`` gave up is ended at once by that thread. ``user`` is the account the
    child has anyway: it makes Python take fork. With vfork the whole interpreter would stand still until the
    new program runs, and nobody could keep the deadline."""

    def __init__(self, words, env, kill):
        self.words, self.child, self.error = list(words), None, None
        self._given_up, self._kill, self._lock = False, kill, threading.Lock()
        self._thread = threading.Thread(target=self._run, args=(words, env), daemon=True)
        self._thread.start()

    def _run(self, words, env):
        child = error = None
        try:
            child = subprocess.Popen(words, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     cwd='/', env=env, user=os.getuid())
        except BaseException as caught:                        # ``call`` raises it again
            error = caught
        with self._lock:
            self.child, self.error, late = child, error, self._given_up
        if late and child is not None:
            _end(child, self._kill)

    def within(self, seconds):
        """Is the start over, well or not, within so many seconds?"""
        self._thread.join(max(0, seconds))
        with self._lock:
            self._given_up = self.child is None and self.error is None
            return not self._given_up

    def poll(self):
        """None while the start, or the child that came of it, is still there; as ``Popen.poll``."""
        if self._thread.is_alive():
            return None
        return self.child.poll() if self.child is not None else 0


def pending(words):
    """Is an earlier call of this process with exactly these words still there, its start included?

    A start that has not come back has no process of its own words yet, so /proc cannot show it."""
    _left[:] = [start for start in _left if start.poll() is None]
    return any(start.words == list(words) for start in _left)


def call(words, env=None, deadline=DEADLINE, out_limit=OUT_LIMIT, err_limit=ERR_LIMIT, kill=os.kill):
    """Run one ``sudo`` or ``tmux`` command and come back within ``deadline`` seconds, its start included and
    whatever it does.

    The output is capped while it is read. Past the deadline or a cap the child is killed and NOT waited
    for: ``sudo`` may run as root by then, the kill is refused, and a wait would have no limit. Only the
    pipes are closed. (``subprocess.run(timeout=)`` kills and then waits.)"""
    _left[:] = [start for start in _left if start.poll() is None]
    end = time.monotonic() + deadline
    start = _Start(words, dict(ENVIRONMENT if env is None else env), kill)
    if not start.within(end - time.monotonic()):
        _left.append(start)
        return Answer('call-timeout')
    if isinstance(start.error, OSError):
        return Answer('route-failed')
    if start.error is not None:
        raise start.error
    child = start.child
    got = {child.stdout: bytearray(), child.stderr: bytearray()}
    limits = {child.stdout: out_limit, child.stderr: err_limit}
    reason = None
    with selectors.DefaultSelector() as ready:
        for pipe in got:
            ready.register(pipe, selectors.EVENT_READ)
        while ready.get_map() and reason is None:
            left = end - time.monotonic()
            if left <= 0:
                reason = 'call-timeout'
                break
            for key, _ in ready.select(left):
                pipe = key.fileobj
                piece = os.read(pipe.fileno(), min(65536, limits[pipe] + 1 - len(got[pipe])))
                got[pipe] += piece
                if not piece:
                    ready.unregister(pipe)
                elif len(got[pipe]) > limits[pipe]:
                    reason = 'bad-output'
                    break
    while reason is None and child.poll() is None:             # it closed its output and is still there
        if time.monotonic() >= end:
            reason = 'call-timeout'
        else:
            time.sleep(0.01)
    if reason is not None and child.poll() is None:
        _left.append(start)
    _end(child, kill)
    if reason is not None:
        return Answer(reason)
    return Answer(None, child.returncode, bytes(got[child.stdout]), bytes(got[child.stderr]))
