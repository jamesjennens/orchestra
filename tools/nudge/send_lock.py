"""The minimal send lock (kittrial-5bb.747 Q9; kittrial-5bb.686 replaces it behind the same interface).

One lock file for the host. Whoever types into a pane holds it from the decision to the last state write. It
excludes only programs that take it: a typer that does not is not stopped (docs/NUDGE_CARRIER.md, R2). The file is
never unlinked or replaced; the kernel drops the lock when the holder's descriptor closes, also when it dies.
"""
import os
import re
import time
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trusted_files  # noqa: E402

HOLDER_BYTES = 128


class Busy:
    """Someone else holds the lock; ``holder`` is what they wrote in it (sanitised), or ``None``."""

    def __init__(self, holder):
        self.holder = holder


class Lease:
    def __init__(self, fd, path, holder, key):
        self._fd = fd
        #: (device, inode) of the locked file.
        self.key = key
        self.path, self.holder, self.acquired_at_mono = path, holder, time.monotonic()

    def valid(self):
        """True while the descriptor is open and the path still names the locked file."""
        if self._fd is None:
            return False
        try:
            found = trusted_files.identity(self.path, single=True)
            return found is not None and found.key == self.key and trusted_files.judge(self._fd).key == self.key
        except (OSError, trusted_files.Unsafe):
            return False

    def release(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


def sanitised(raw):
    return re.sub(r'[^A-Za-z0-9_.:-]', '', raw[:HOLDER_BYTES].decode('ascii', 'ignore'))[:HOLDER_BYTES] or None


def acquire(path, holder):
    """A ``Lease``, or ``Busy``, without waiting. ``trusted_files.Unsafe`` when the file must not be used.

    The caller has already refused aliases (``trusted_files.refuse_aliases``): the holder is written here."""
    try:
        fd, found = trusted_files.open_file(path, single=True,
                                            how=('O_CREAT', 'O_RDWR', 'O_NOFOLLOW', 'O_NONBLOCK'))
    except trusted_files.Missing:
        raise trusted_files.Unsafe('directory')
    try:
        import fcntl  # not before the file was opened: a system without it has been refused there
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            busy = Busy(sanitised(os.pread(fd, HOLDER_BYTES, 0)))
            os.close(fd)
            return busy
        lease = Lease(fd, path, holder, found.key)
        if not lease.valid():
            raise trusted_files.Unsafe('replaced')
        os.ftruncate(fd, 0)
        os.pwrite(fd, holder.encode('ascii', 'replace')[:HOLDER_BYTES - 1] + b'\n', 0)
        return lease
    except OSError:
        os.close(fd)
        raise trusted_files.Unsafe('lock')
    except BaseException:
        os.close(fd)
        raise
