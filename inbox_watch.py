"""Event-driven, foreground watch of one actor's private inbox (Linux)."""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('inbox_watch.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)

import argparse
import ctypes
import os
import select
import struct
from pathlib import Path
from overdue_inbox import _safe_info

_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_UNMOUNT = 0x00002000
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_EVENT = struct.Struct('iIII')


class Watch:
    def __init__(self, directory):
        if (not sys.platform.startswith('linux') or os.name != 'posix'
                or any(not hasattr(os, name) for name in ('getuid', 'O_DIRECTORY', 'O_NOFOLLOW'))):
            raise ValueError('The inbox watcher requires Linux and POSIX filesystem support')
        self.directory = Path(directory)
        dfd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_info(dfd, directory=True)
            libc = ctypes.CDLL(None, use_errno=True)
            self.fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
            if self.fd < 0:
                raise OSError(ctypes.get_errno(), 'inotify_init1 failed')
            if libc.inotify_add_watch(self.fd, os.fsencode('/proc/self/fd/%d' % dfd),
                                      _IN_CLOSE_WRITE | _IN_MOVED_TO | _IN_DELETE_SELF | _IN_MOVE_SELF) < 0:
                error = ctypes.get_errno()
                self.close()
                raise OSError(error, 'inotify_add_watch failed')
        finally:
            os.close(dfd)

    def wait(self, timeout=None):
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return False
        events = os.read(self.fd, 65536)
        offset = 0
        while offset + _EVENT.size <= len(events):
            _wd, mask, _cookie, length = _EVENT.unpack_from(events, offset)
            offset += _EVENT.size
            name = events[offset:offset + length].split(b'\0', 1)[0]
            offset += length
            if mask & _IN_Q_OVERFLOW:
                raise OSError('Inbox watch overflow; reread owed before watching again')
            if mask & (_IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED | _IN_UNMOUNT):
                raise OSError('Inbox folder went away; reread owed and restart the watch')
            if name == b'inbox' and mask & (_IN_CLOSE_WRITE | _IN_MOVED_TO):
                return True
        return False

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    watcher = Watch(args.directory)
    try:
        while not watcher.wait():
            pass
        print('inbox changed; reread your owed set')
    finally:
        watcher.close()


if __name__ == '__main__':
    main()
