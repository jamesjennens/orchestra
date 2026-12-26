#!/usr/bin/python3 -I
"""The listing helper of donewatch v2 (kittrial-wxae, slice S1): which markers are in these folders?

The watcher runs it as a lane user, through sudo, once per lane user and pass. Root installs a copy of this file as
/usr/local/libexec/orchestra-donewatch-list::

    sudo -n -u USER -- /usr/local/libexec/orchestra-donewatch-list FOLDER...

It lists each named folder, one level deep, and looks at the names of the four marker families only. It follows no link
at any place of a path, opens no marker, reads no contents, runs nothing and writes to its standard output only. A name
that is no good marker name is counted and never shown.

The answer is ASCII lines. INDEX is the folder's position in the arguments, from 0; a folder is never named::

    F INDEX MODE_HEX UID INODE MTIME_NS NAMES_READ ODD_NAMES whole|entries|markers
    M INDEX MODE_HEX INODE MTIME_NS SIZE NAME
    E INDEX ERRNO_NAME|LINK|NOTDIR|deadline|output-full
    END NUMBER_OF_FOLDERS

Each folder has exactly one F or E line, in the order of the arguments, and its M lines come right after its F. Exit
code 0 goes with a whole answer and 2 with a whole refusal, which is one line and no END. 1 says that the answer or the
refusal could not be written, or only a part of it. Only what comes with 0 is an answer.
"""
import errno
import os
import re
import signal
import stat
import sys
import time
import types

MAX_FOLDERS = 512
MAX_PATH = 512
MAX_NAMES = 1024
MAX_MARKERS = 64
#: Bytes of a whole answer, END included. The reader gives up at 256 KiB.
OUTPUT_CAP = 200 * 1024
#: Seconds. At the first the folders left are reported; at the second the system ends this process.
SOFT_DEADLINE, ALARM = 8, 10

SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
MARKER = re.compile(r'(?:DONE|BLOCKED|QUESTION|QUESTIONS)-[A-Za-z0-9][A-Za-z0-9._-]{0,95}', re.ASCII)
FAMILIES = ('DONE-', 'BLOCKED-', 'QUESTION-', 'QUESTIONS-')

#: Some systems lack some of these flags. The import works there all the same, and main() refuses to run.
ANCESTOR_FLAGS = ('O_PATH', 'O_DIRECTORY', 'O_NOFOLLOW')
FOLDER_FLAGS = ('O_RDONLY', 'O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK')
ALARM_PARTS = ('alarm', 'SIGALRM', 'pthread_sigmask')
LACKING = 'this system lacks what the look needs'

DEADLINE, OUTPUT_FULL = 'deadline', 'output-full'
LONGEST_WORD = max([DEADLINE, OUTPUT_FULL, 'LINK', 'NOTDIR', *errno.errorcode.values()], key=len)

#: The four system calls that listing() uses. stat() is given a name below a descriptor, or a descriptor alone.
FILES = types.SimpleNamespace(open=os.open, stat=os.stat, scandir=os.scandir, close=os.close)


class Late(Exception):
    """The soft deadline has passed."""


class NotAFolder(Exception):
    """A component of the path is a link (LINK) or something else that is no folder (NOTDIR)."""


def flags(names):
    value = 0
    for name in names:
        value |= getattr(os, name, 0)
    return value


def closed_path(path):
    """True for an absolute path of plain segments, by the rule of donewatch.py: no ``..``, space or empty part."""
    return isinstance(path, str) and path.startswith('/') and len(path) <= MAX_PATH and \
        all(SEGMENT.fullmatch(part) for part in path[1:].split('/'))


def error_line(index, word):
    return b'E %d %s\n' % (index, word.encode('ascii'))


def listing(folders, out, clock, files):
    """Look at ``folders`` (closed absolute paths) and give the answer to ``out``, as bytes, in whole lines.

    ``clock`` gives seconds that never go back, and ``files`` has the four calls of FILES. This function sets no alarm,
    reads no argument of the program and does not exit: main() does. A folder's lines are given only once it is
    finished, so one that the deadline or the output cap interrupts has its E line and nothing else.
    """
    end = clock() + SOFT_DEADLINE

    def in_time():
        if clock() >= end:
            raise Late

    last = b'END %d\n' % len(folders)
    # What must still fit after the folder at hand: END, and the longest E line of every folder after it.
    room = OUTPUT_CAP - len(last) - sum(len(error_line(index, LONGEST_WORD)) for index in range(len(folders)))
    stopped = None
    for index, folder in enumerate(folders):
        room += len(error_line(index, LONGEST_WORD))
        lines = None
        if not stopped:
            try:
                lines = look(index, folder, files, in_time)
                if len(lines) > room:
                    lines, stopped = None, OUTPUT_FULL
            except Late:
                stopped = DEADLINE
            except NotAFolder as error:
                lines = error_line(index, str(error))
            except OSError as error:
                lines = error_line(index, errno.errorcode.get(error.errno, 'EIO'))
        if lines is None:
            lines = error_line(index, stopped)
        room -= len(lines)
        out(lines)
    out(last)


def look(index, folder, files, in_time):
    """The F line and the M lines of one folder. Every descriptor is closed when it returns or raises."""
    held = []
    try:
        descend(folder, held, files, in_time)
        lines = read_folder(index, held[-1], files, in_time)
    except BaseException:
        close_all(held, files)  # what stopped the look is the answer, not a close that failed after it
        raise
    failed = close_all(held, files)
    if failed:
        raise failed
    return lines


def close_all(held, files):
    """Close every descriptor in ``held``, once each, whatever the others do; returns the first error."""
    first = None
    while held:
        try:
            files.close(held.pop())
        except OSError as error:
            first = first or error
    return first


def descend(folder, held, files, in_time):
    """Open ``folder`` from / down, each component below the descriptor of the one before; it ends as ``held[-1]``."""
    in_time()
    held.append(files.open('/', flags(ANCESTOR_FLAGS)))
    parts = folder[1:].split('/')
    for place, name in enumerate(parts, 1):
        in_time()
        try:
            fd = files.open(name, flags(FOLDER_FLAGS if place == len(parts) else ANCESTOR_FLAGS), dir_fd=held[-1])
        except OSError as error:
            if error.errno not in (errno.ENOTDIR, errno.ELOOP):
                raise
            in_time()
            mode = files.stat(name, dir_fd=held[-1], follow_symlinks=False).st_mode
            raise NotAFolder('LINK' if stat.S_ISLNK(mode) else 'NOTDIR')
        held.append(fd)
        files.close(held.pop(0))  # out of the list first, so that no number is closed twice


def read_folder(index, fd, files, in_time):
    """One level of names. The folder's own record is read first: a change during the look shows in the next one."""
    in_time()
    own = files.stat(fd)
    read = odd = 0
    ended, markers = 'whole', {}
    in_time()
    with files.scandir(fd) as entries:
        for entry in entries:
            in_time()
            if read == MAX_NAMES:
                ended = 'entries'
                break
            read += 1
            name = entry.name
            if not MARKER.fullmatch(name):
                odd += name.startswith(FAMILIES)
                continue
            if name in markers:  # a folder that changes while it is read may give a name twice
                continue
            if len(markers) == MAX_MARKERS:
                ended = 'markers'
                break
            try:
                info = files.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:  # removed since its name was read: it is not there, and that is no error
                continue
            markers[name] = b'M %d %x %d %d %d %s\n' % (index, info.st_mode, info.st_ino, info.st_mtime_ns,
                                                        info.st_size, name.encode('ascii'))
    first = b'F %d %x %d %d %d %d %d %s\n' % (index, own.st_mode, own.st_uid, own.st_ino, own.st_mtime_ns, read, odd,
                                             ended.encode('ascii'))
    return first + b''.join(markers.values())


def refusal(folders):
    """Why the program will not run with these arguments, in one line of printable ASCII, or None."""
    if not folders:
        return 'no folder is given'
    if len(folders) > MAX_FOLDERS:
        return '%d folders are given, and %d is the most' % (len(folders), MAX_FOLDERS)
    for folder in folders:
        if not closed_path(folder):
            shown = ''.join(c if ' ' <= c <= '~' else '?' for c in folder[:40]) + ('...' if len(folder) > 40 else '')
            return 'not an absolute plain path: %s' % shown
    return None


def write_all(data):
    """All of ``data`` to the standard output, or False. No buffer is left that the interpreter would flush later."""
    try:
        while data:
            taken = os.write(1, data)
            if not taken:
                return False
            data = data[taken:]
    except OSError:
        return False
    return True


def refuse(reason):
    """Write the one line of a refusal; returns the exit code: 2 if all of it was written, otherwise 1."""
    return 2 if write_all(b'refused: %s\n' % reason.encode('ascii')) else 1


def main(folders):
    if any(not hasattr(signal, name) for name in ALARM_PARTS):
        return refuse(LACKING)  # the one line without an alarm behind it: this system has none
    # The caller may not be able to end this process, which runs as another user. So the system does, even if the
    # signal was ignored or blocked in the caller, and even in the middle of a system call that hangs.
    # Nobody switches the alarm off: it stays armed until the process is gone, for the writing of the answer and the end
    # of the interpreter can hang too. So whoever calls main() in a process of his own must switch it off afterwards.
    # An alarm that comes after a whole answer was written ends this process with -14. For the watcher that answer is no
    # evidence, for only exit code 0 counts, and its next pass looks again.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.alarm(ALARM)
    if any(not hasattr(os, name) for name in ANCESTOR_FLAGS + FOLDER_FLAGS):
        return refuse(LACKING)
    reason = refusal(folders)
    if reason:
        return refuse(reason)
    answer = []
    listing(folders, answer.append, time.monotonic, FILES)
    return 0 if write_all(b''.join(answer)) else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
