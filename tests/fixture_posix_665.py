"""Capabilities needed by the private POSIX inbox and Linux watcher tests."""
import os
import sys

def _has_file_locking():
    try:
        import fcntl
    except ImportError:
        return False
    return True

POSIX_INBOX = (os.name == 'posix' and _has_file_locking()
               and all(hasattr(os, name) for name in ('getuid', 'O_NOFOLLOW', 'O_DIRECTORY')))
LINUX_WATCH = POSIX_INBOX and sys.platform.startswith('linux')
