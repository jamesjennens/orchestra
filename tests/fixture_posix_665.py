"""Capabilities needed by the private POSIX inbox and Linux watcher tests."""
import os
import sys

try:
    import fcntl
except ImportError:
    fcntl = None

POSIX_INBOX = (os.name == 'posix' and fcntl is not None
               and all(hasattr(os, name) for name in ('getuid', 'O_NOFOLLOW', 'O_DIRECTORY')))
LINUX_WATCH = POSIX_INBOX and sys.platform.startswith('linux')
