"""The file rules of the coordinator watch (kittrial-5bb.747, plan 3.9): every role goes through here.

A path is walked from ``/`` one directory at a time, each opened without following a link and relative to the one
before it. Each must belong to root or to this user and must not be writable by group or others: there is no
exception for a sticky directory such as /tmp. The file itself is judged on the descriptor that is then used.
POSIX only: any other system is refused (``Unsafe('not-posix')``). Nothing here imports a POSIX-only module.
"""
import errno
import os
import secrets
import stat
from collections import namedtuple

#: What a role file is: ``key`` is (device, inode), ``links`` its number of names.
Identity = namedtuple('Identity', 'key links')
READ = 'O_RDONLY', 'O_NOFOLLOW', 'O_NONBLOCK'
#: What the checks below are made of; Windows has none of them.
NEEDED = 'getuid', 'O_NOFOLLOW', 'O_DIRECTORY', 'O_NONBLOCK'


class Missing(Exception):
    """There is no such file (or a directory on the way to it does not exist)."""


class Unsafe(Exception):
    """The file cannot be read, or is not one this program may trust. The text is one of a few fixed codes."""


class WriteFailed(Exception):
    """The new bytes are not proved to be in place. ``renamed`` is True when the new file may already be there."""

    def __init__(self, code, renamed=False):
        super().__init__(code)
        self.renamed = renamed


def need_posix():
    """No owner or no way to refuse a link: no file can be trusted here. Asked at each use, before anything is opened."""
    if not all(hasattr(os, name) for name in NEEDED):
        raise Unsafe('not-posix')


def flags(*names):
    return sum(getattr(os, name) for name in names)


def usable_path(path):
    """An absolute path in its one plain spelling, so that two equal paths are equal strings."""
    return isinstance(path, str) and '\0' not in path and os.path.isabs(path) and not path.startswith('//') \
        and os.path.normpath(path) == path and path != '/'


def open_parent(path):
    """A descriptor of the directory that holds ``path``, reached by a trusted chain; the caller closes it."""
    need_posix()
    if not usable_path(path):
        raise Unsafe('path')
    here = os.open('/', flags('O_RDONLY', 'O_DIRECTORY'))
    try:
        parts = [part for part in os.path.dirname(path).split('/') if part]
        for part in [None] + parts:
            if part is not None:
                try:
                    below = os.open(part, flags('O_RDONLY', 'O_DIRECTORY', 'O_NOFOLLOW'), dir_fd=here)
                except OSError as error:
                    if error.errno == errno.ENOENT:
                        raise Missing('directory')
                    raise Unsafe('directory')
                os.close(here)
                here = below
            info = os.fstat(here)
            if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                raise Unsafe('directory')
        return here
    except BaseException:
        os.close(here)
        raise


def judge(fd, private=True, single=False):
    """The ``Identity`` of an open file, or ``Unsafe``: regular, this user's, closed to others."""
    need_posix()
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise Unsafe('not-regular')
    if info.st_uid != os.getuid():
        raise Unsafe('owner')
    if private and info.st_mode & 0o077:
        raise Unsafe('mode')
    if single and info.st_nlink != 1:
        raise Unsafe('links')
    return Identity((info.st_dev, info.st_ino), info.st_nlink)


def open_file(path, single=False, how=None, mode=0o600):
    """``(fd, Identity)`` of a trusted file. O_NONBLOCK: a FIFO is refused here, it never blocks the open."""
    parent = open_parent(path)
    try:
        try:
            fd = os.open(os.path.basename(path), flags(*(how or READ)), mode, dir_fd=parent)
        except OSError as error:
            if error.errno == errno.ENOENT:
                raise Missing('file')
            raise Unsafe('link' if error.errno == errno.ELOOP else 'open')
    finally:
        os.close(parent)
    try:
        return fd, judge(fd, single=single)
    except BaseException:
        os.close(fd)
        raise


def identity(path, single=False):
    """The ``Identity`` of the file at ``path``, or ``None`` when there is none."""
    try:
        fd, found = open_file(path, single)
    except Missing:
        return None
    os.close(fd)
    return found


def read_all(fd, limit):
    """At most ``limit`` bytes from where ``fd`` stands."""
    parts, left = [], limit
    while left:
        part = os.read(fd, left)
        if not part:
            break
        parts.append(part)
        left -= len(part)
    return b''.join(parts)


def read_private(path, limit, single=False):
    """The bytes of a trusted file of at most ``limit`` bytes."""
    fd, _ = open_file(path, single)
    try:
        data = read_all(fd, limit + 1)
    except OSError:
        raise Unsafe('read')
    finally:
        os.close(fd)
    if len(data) > limit:
        raise Unsafe('too-large')
    return data


def fsync_file(fd):
    os.fsync(fd)


def fsync_directory(fd):
    os.fsync(fd)


def write_atomic(path, data, forbidden=(), allowed=lambda: True):
    """Replace ``path`` by a file that holds ``data``: a new file beside it, fsync, rename, fsync of the directory,
    then the bytes are read back. ``forbidden``: identities the destination must not have (another role's file).
    ``allowed`` is asked right before the rename: when it says no, the old file stays."""
    parent, temp, renamed = None, None, False
    try:
        parent = open_parent(path)
        name = os.path.basename(path)
        found = identity(path, single=True)
        if found is not None and found.key in forbidden:
            raise WriteFailed('alias')
        trial = '.%s.%s' % (name, secrets.token_hex(8))
        fd = os.open(trial, flags('O_WRONLY', 'O_CREAT', 'O_EXCL', 'O_NOFOLLOW'), 0o600, dir_fd=parent)
        temp = trial
        try:
            rest = memoryview(data)
            while rest:
                rest = rest[os.write(fd, rest):]
            fsync_file(fd)
        finally:
            os.close(fd)
        if not allowed():
            raise WriteFailed('lease-lost')
        # Microseconds remain between that answer and this rename, in which the lock can still be lost. No rename can
        # close that gap; it is known and accepted (kittrial-5bb.747, round 5).
        os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        temp, renamed = None, True
        fsync_directory(parent)
        if read_private(path, len(data) + 1, single=True) != data:
            raise WriteFailed('read-back', renamed=True)
    except WriteFailed:
        raise
    except (OSError, Missing, Unsafe):
        raise WriteFailed('write', renamed)
    finally:
        if temp is not None:
            try:
                os.unlink(temp, dir_fd=parent)
            except OSError:
                pass
        if parent is not None:
            os.close(parent)


def refuse_aliases(paths, written):
    """Refuse two roles that are one file, by path or by inode, before anything is written (plan 3.9).

    ``paths``: every role path and the config; ``written``: those this program writes, which must also have a
    single name. A source that is missing or cannot be trusted is not an alias; its own read reports it. Returns
    the identities found, by path."""
    need_posix()
    if len(set(paths)) != len(paths):
        raise Unsafe('alias')
    found = {}
    for path in paths:
        try:
            one = identity(path, single=path in written)
        except Unsafe:
            if path in written:
                raise
            continue
        if one is not None:
            if one.key in found.values():
                raise Unsafe('alias')
            found[path] = one.key
    return found
