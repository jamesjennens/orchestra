"""Lint a staged task folder before it goes out (kittrial-5bb.749).

  stage_lint.py FOLDER [--brief PATH] [--json]

FOLDER is a stage: the files a worker or reviewer gets, a sums file, and the brief (a TASK-*.md). The rules:

  L1  the folder, the sums file and path containment: exactly one sums file (SHA256SUMS or SHA256SUMS.stage); every
      regular file listed and its digest matching; no symlink, FIFO, socket or device; every path from the sums file
      or the brief relative and inside the folder. The brief is --brief PATH, or else the one TASK-*.md at the top.

Everything below FOLDER is reached from one directory descriptor, component by component, with O_NOFOLLOW and
O_NONBLOCK, and every opened descriptor is judged by fstat: a path can never leave the folder and a FIFO never
blocks. A top-level examples/ folder is still checked by L1.

Exit codes: 0 clean; 1 refused, with every finding listed (rule, path, reason): every failure that comes from the
stage's content is a finding; 2 usage or tool error only: bad arguments, FOLDER cannot be opened as a directory, the
scratch folder cannot be made, Python older than 3.10.

Nothing outside $TMPDIR is written; the scratch folder is removed at exit. Python >= 3.10, standard library only.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('stage_lint.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile

EXIT_CLEAN, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2
#: Files are hashed in blocks of this size, never read whole (review_workflow.py BUNDLE_BLOCK_BYTES).
BLOCK_BYTES = 1024 * 1024
SUMS_MAX_BYTES = 1024 * 1024
BRIEF_MAX_BYTES = 1024 * 1024
WALK_MAX_DEPTH = 8
WALK_MAX_ENTRIES = 10000
SUMS_NAMES = ('SHA256SUMS', 'SHA256SUMS.stage')
EXAMPLES = 'examples'
NOT_REGULAR = 'not a regular file'
SUMS_LINE = re.compile(r'^([0-9a-fA-F]{64}) ([ *])(.*)$')
DRIVE_LETTER = re.compile(r'^[A-Za-z]:')
_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
#: The FOLDER itself, and each folder of a path opened component by component.
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
#: A subfolder met during the walk.
WALK_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
#: A file: never through a symlink, and never blocking on a FIFO swapped in after the walk looked.
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC


class ToolError(Exception):
    """Usage or tool error: exit 2."""


class Refused(Exception):
    """A path from the sums file or the brief that may not be opened; the argument is the reason."""


class Report:
    def __init__(self):
        self.findings = []
        self.notes = []
        self.brief = None

    def find(self, rule, path, reason):
        self.findings.append({'rule': rule, 'path': path, 'reason': reason})

    def note(self, path, text):
        self.notes.append({'path': path, 'note': text})


def containment_problem(path):
    """Why ``path`` (from the sums file or the brief) may not be opened, or None."""
    if '\x00' in path:
        return 'path holds a NUL'
    if path.startswith('/'):
        return 'path is absolute: it leaves the folder'
    if DRIVE_LETTER.match(path):
        return 'path starts with a drive letter'
    if '\\' in path:
        return 'path holds a backslash'
    rest = path[2:] if path.startswith('./') else path
    for segment in rest.split('/'):
        if segment == '..':
            return 'path leaves the folder (a .. segment)'
        if segment == '':
            return 'path has an empty segment'
        if segment == '.':
            return 'path has a . segment'
    return None


def contained(path):
    """The normalized form of a relative path inside the folder (at most one leading ./ removed), or Refused."""
    reason = containment_problem(path)
    if reason:
        raise Refused(reason)
    if path.startswith('./'):
        path = path[2:]
    return path


def shown(path):
    """A path as a finding shows it: printable, with NUL and other controls escaped."""
    return ''.join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in path)


class Walk:
    """Every entry below FOLDER, reached from its descriptor."""

    def __init__(self):
        self.regular = {}       # relative path -> (st_dev, st_ino) seen by the walk
        self.flagged = set()    # relative paths refused by the walk (not regular, changed, too deep)
        self.top = []           # names at the top of the folder
        self.entries = 0

    def is_flagged(self, rel):
        return any(rel == bad or rel.startswith(bad + '/') for bad in self.flagged)


class _WalkStop(Exception):
    pass


def _kind(mode):
    for test, name in ((stat.S_ISLNK, 'a symlink'), (stat.S_ISFIFO, 'a FIFO'), (stat.S_ISSOCK, 'a socket'),
                       (stat.S_ISCHR, 'a character device'), (stat.S_ISBLK, 'a block device'),
                       (stat.S_ISDIR, 'a folder')):
        if test(mode):
            return name
    return 'of an unknown type'


def walk(root_fd, report):
    found = Walk()

    def visit(fd, prefix, depth):
        try:
            names = sorted(os.listdir(fd))
        except OSError as error:
            report.find('L1', prefix.rstrip('/') or '.', 'folder cannot be listed: %s' % error.strerror)
            return
        if not prefix:
            found.top = names
        for name in names:
            rel = prefix + name
            found.entries += 1
            if found.entries > WALK_MAX_ENTRIES:
                report.find('L1', '.', 'more than %d entries in the folder' % WALK_MAX_ENTRIES)
                raise _WalkStop()
            try:
                looked = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                report.find('L1', rel, 'vanished during the walk')
                found.flagged.add(rel)
                continue
            if stat.S_ISREG(looked.st_mode):
                found.regular[rel] = (looked.st_dev, looked.st_ino)
                continue
            if not stat.S_ISDIR(looked.st_mode):
                report.find('L1', rel, '%s (%s)' % (NOT_REGULAR, _kind(looked.st_mode)))
                found.flagged.add(rel)
                continue
            if depth >= WALK_MAX_DEPTH:
                report.find('L1', rel, 'deeper than %d folders' % WALK_MAX_DEPTH)
                found.flagged.add(rel)
                continue
            try:
                sub = os.open(name, WALK_DIR_FLAGS, dir_fd=fd)
            except OSError:
                report.find('L1', rel, 'not a folder when opened: it changed during the walk')
                found.flagged.add(rel)
                continue
            try:
                opened = os.fstat(sub)
                if (not stat.S_ISDIR(opened.st_mode)
                        or (opened.st_dev, opened.st_ino) != (looked.st_dev, looked.st_ino)):
                    report.find('L1', rel, 'not the folder the walk saw: it changed during the walk')
                    found.flagged.add(rel)
                    continue
                visit(sub, rel + '/', depth + 1)
            finally:
                os.close(sub)

    try:
        visit(root_fd, '', 0)
    except _WalkStop:
        pass
    return found


def open_inside(root_fd, rel):
    """Open the regular file ``rel`` (already contained) from the folder's descriptor, component by component.

    Returns (fd, fstat) or raises Refused. Every folder is opened with O_NOFOLLOW relative to its parent's
    descriptor, the file with O_NOFOLLOW and O_NONBLOCK, and the descriptor is judged by fstat."""
    parts = rel.split('/')
    fd = root_fd
    folders = []
    try:
        for part in parts[:-1]:
            try:
                fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            except (OSError, ValueError):
                raise Refused('a folder of the path cannot be opened as a folder') from None
            folders.append(fd)
        try:
            handle = os.open(parts[-1], FILE_FLAGS, dir_fd=fd)
        except (OSError, ValueError) as error:
            if getattr(error, 'errno', None) == errno.ELOOP:     # a symlink under O_NOFOLLOW
                raise Refused('%s (a symlink)' % NOT_REGULAR) from None
            raise Refused('cannot be opened') from None
    finally:
        for folder in folders:
            os.close(folder)
    try:
        info = os.fstat(handle)
    except OSError:
        os.close(handle)
        raise Refused('cannot be examined') from None
    if not stat.S_ISREG(info.st_mode):
        os.close(handle)
        raise Refused('%s (%s when opened)' % (NOT_REGULAR, _kind(info.st_mode)))
    return handle, info


def open_listed(root_fd, rel, found):
    """open_inside, and the descriptor must be the file the walk saw."""
    handle, info = open_inside(root_fd, rel)
    if (info.st_dev, info.st_ino) != found.regular.get(rel):
        os.close(handle)
        raise Refused('not the file the walk saw: it changed during the lint')
    return handle, info


def hash_fd(handle):
    digest = hashlib.sha256()
    while True:
        block = os.read(handle, BLOCK_BYTES)
        if not block:
            break
        digest.update(block)
    return digest.hexdigest()


def read_small(handle, limit):
    """At most ``limit`` bytes of the descriptor; None when the file is longer."""
    data = b''
    while len(data) <= limit:
        block = os.read(handle, min(BLOCK_BYTES, limit + 1 - len(data)))
        if not block:
            return data
        data += block
    return None


class Stage:
    """What L1 established: the walk, the sums entries, the brief."""

    def __init__(self, root_fd, scratch, report):
        self.root_fd = root_fd
        self.scratch = scratch
        self.report = report
        self.walk = None
        self.sums_name = None
        self.entries = []           # (line number, digest, relative path)
        self.checked = set()        # listed regular files whose digest matched
        self.brief_rel = None
        self.brief_text = None


def read_sums(stage):
    report, found = stage.report, stage.walk
    present = [name for name in SUMS_NAMES if name in found.top]
    if not present:
        report.find('L1', '.', 'no sums file: exactly one of SHA256SUMS or SHA256SUMS.stage is needed')
        return
    if len(present) > 1:
        report.find('L1', '.', 'two sums files (SHA256SUMS and SHA256SUMS.stage): exactly one is allowed')
        return
    name = present[0]
    stage.sums_name = name
    if name not in found.regular:
        return                                          # the walk refused it already
    try:
        handle, _ = open_listed(stage.root_fd, name, found)
    except Refused as refused:
        report.find('L1', name, str(refused))
        return
    try:
        data = read_small(handle, SUMS_MAX_BYTES)
    finally:
        os.close(handle)
    if data is None:
        report.find('L1', name, 'longer than %d bytes' % SUMS_MAX_BYTES)
        return
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        report.find('L1', name, 'not UTF-8')
        return
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    seen = {}
    for number, line in enumerate(lines, 1):
        if line.startswith('\\'):
            report.find('L1', '%s:%d' % (name, number), 'escaped sums line refused (a backslash form)')
            continue
        match = SUMS_LINE.match(line)
        if not match:
            report.find('L1', '%s:%d' % (name, number), 'malformed sums line')
            continue
        try:
            rel = contained(match.group(3))
        except Refused as refused:
            report.find('L1', shown(match.group(3)), '%s (%s line %d)' % (refused, name, number))
            continue
        if rel in seen:
            report.find('L1', rel, 'listed twice (%s lines %d and %d)' % (name, seen[rel], number))
            continue
        seen[rel] = number
        stage.entries.append((number, match.group(1).lower(), rel))


def check_entries(stage):
    report, found = stage.report, stage.walk
    for index, (number, digest, rel) in enumerate(stage.entries):
        if found.is_flagged(rel):
            report.note(rel, 'not checked: refused by L1')
            continue
        if rel not in found.regular:
            report.find('L1', rel, 'listed in the sums file but not in the folder')
            continue
        try:
            handle, _ = open_listed(stage.root_fd, rel, found)
        except Refused as refused:
            report.find('L1', rel, str(refused))
            continue
        try:
            actual = check_file(stage, rel, handle)
        finally:
            os.close(handle)
        if actual is None:
            continue
        if actual != digest:
            report.find('L1', rel, 'digest does not match the sums file (line %d)' % number)
            continue
        stage.checked.add(rel)
    listed = set(rel for _, _, rel in stage.entries)
    for rel in sorted(found.regular):
        if rel != stage.sums_name and rel not in listed:
            report.find('L1', rel, 'not listed in the sums file')


def check_file(stage, rel, handle):
    """The digest of one listed file, read from its descriptor."""
    return hash_fd(handle)


def choose_brief(stage, brief):
    report, found = stage.report, stage.walk
    if brief is not None:
        try:
            rel = contained(brief)
        except Refused as refused:
            report.find('L1', shown(brief), '%s (--brief)' % refused)
            return
    else:
        tasks = [name for name in found.top if name.startswith('TASK-') and name.endswith('.md')]
        if not tasks:
            report.find('L1', '.', 'no TASK-*.md at the top of the folder: name the brief with --brief')
            return
        if len(tasks) > 1:
            report.find('L1', '.', '%d TASK-*.md files at the top of the folder (%s): name the brief with --brief'
                        % (len(tasks), ', '.join(tasks)))
            return
        rel = tasks[0]
    stage.brief_rel = report.brief = rel
    if found.is_flagged(rel):
        return                                          # the walk refused it already
    if rel not in found.regular:
        report.find('L1', rel, 'the brief is not in the folder')
        return
    try:
        handle, _ = open_listed(stage.root_fd, rel, found)
    except Refused as refused:
        report.find('L1', rel, str(refused))
        return
    try:
        data = read_small(handle, BRIEF_MAX_BYTES)
    finally:
        os.close(handle)
    if data is None:
        report.find('L1', rel, 'the brief is longer than %d bytes' % BRIEF_MAX_BYTES)
        return
    try:
        stage.brief_text = data.decode('utf-8')
    except UnicodeDecodeError:
        report.find('L1', rel, 'the brief is not UTF-8')


def _clear_and_retry(function, path, _info):
    try:
        os.chmod(path, stat.S_IRWXU)
        function(path)
    except OSError:
        pass


def lint(folder, brief=None):
    """Run every rule over FOLDER; returns the Report. Raises ToolError for exit 2."""
    try:
        root_fd = os.open(folder, DIR_FLAGS)
    except (OSError, ValueError) as error:
        raise ToolError('%s cannot be opened as a folder (%s); nothing was checked'
                        % (folder, getattr(error, 'strerror', None) or error)) from None
    try:
        try:
            scratch = tempfile.mkdtemp(prefix='stage-lint-')
        except OSError as error:
            raise ToolError('the scratch folder cannot be made under %s: %s'
                            % (tempfile.gettempdir(), error.strerror)) from None
        try:
            report = Report()
            stage = Stage(root_fd, scratch, report)
            stage.walk = walk(root_fd, report)
            read_sums(stage)
            check_entries(stage)
            choose_brief(stage, brief)
            return report
        finally:
            shutil.rmtree(scratch, onerror=_clear_and_retry)
    finally:
        os.close(root_fd)


def render(report, folder, code):
    lines = ['stage_lint.py: %s' % folder]
    if report.brief:
        lines.append('brief: %s' % shown(report.brief))
    for finding in report.findings:
        lines.append('%s %s: %s' % (finding['rule'], shown(finding['path']), finding['reason']))
    for note in report.notes:
        lines.append('note %s: %s' % (shown(note['path']), note['note']))
    lines.append('result: CLEAN' if code == EXIT_CLEAN else 'result: REFUSED (%d findings)' % len(report.findings))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='stage_lint.py', description=__doc__.split('\n\n')[0],
                                     epilog='Exit codes: 0 clean, 1 refused (every finding listed), 2 usage or tool '
                                            'error. See the module docstring.')
    parser.add_argument('folder', metavar='FOLDER', help='the staged folder')
    parser.add_argument('--brief', metavar='PATH', help='the brief, a path inside FOLDER (default: the one '
                                                        'TASK-*.md at its top)')
    parser.add_argument('--json', action='store_true', help='print the report as JSON')
    try:
        args = parser.parse_args(argv)
    except SystemExit as exit_:
        return exit_.code if isinstance(exit_.code, int) else EXIT_USAGE
    try:
        report = lint(args.folder, args.brief)
    except ToolError as error:
        sys.stderr.write('stage_lint.py: %s\n' % error)
        return EXIT_USAGE
    code = EXIT_REFUSED if report.findings else EXIT_CLEAN
    if args.json:
        sys.stdout.write(json.dumps({'folder': args.folder, 'brief': report.brief, 'exit': code,
                                     'findings': report.findings, 'notes': report.notes},
                                    indent=2, sort_keys=True) + '\n')
    else:
        sys.stdout.write(render(report, args.folder, code) + '\n')
    return code


if __name__ == '__main__':
    sys.exit(main())
