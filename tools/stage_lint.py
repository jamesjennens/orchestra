r"""Lint a staged task folder before it goes out (kittrial-5bb.749).

  stage_lint.py FOLDER [--brief PATH] [--json]

FOLDER is a stage: the files a worker or reviewer gets, a sums file, and the brief (a TASK-*.md). The rules:

  L1  the folder, the sums file and path containment: exactly one sums file (SHA256SUMS or SHA256SUMS.stage); every
      regular file listed and its digest matching; no symlink, FIFO, socket or device; every path from the sums file
      or the brief relative and inside the folder. The brief is --brief PATH, or else the one TASK-*.md at the top.
  L2  the brief (templates/BRIEF.md): exactly one ```brief-v2 (or ~~~brief-v2) block of key: value lines whose
      fields follow the template's rules (L2.1-L2.11), and the canonical undefined-term line outside any fence
      (L2.12). Every binding-inputs path is a listed regular file of the stage.
  L3  a full base bundle: base-bundle has no prerequisite, and base-sha is a commit reachable from one of its heads
      (it need not be advertised).
  L4  every *.bundle (examples/ apart), named by the brief or not: an anchored v2/v3 signature, a terminated header
      under its caps, accepted ref names, at least one head; loaded by passes, each bundle tried only once its
      prerequisites are commits, so a thin bundle is allowed when the stage resolves it and refused, naming each
      missing prerequisite, when it does not; a thin bundle whose heads add no commit is prerequisite-only. The
      byte cap holds on the size and again on the running total of the copy, so a bundle that grows is refused.
  L5  the chain checks out: git fsck --connectivity-only over every advertised head of every bundle; for kind build,
      review and delta-review, head-bundle advertises head-sha under refs/heads/<branch>, base-sha is an ancestor of
      head-sha, and commits-on-base is the count of base..head.
  L6  heredoc hazards: in the brief's shell fences (``` or ~~~, bare, sh or bash) and in every *.sh file L1 passed,
      an unquoted heredoc delimiter whose body holds $, a backtick or $( (triage row 2026-12-17T06:27:02Z). A quoted
      delimiter ('EOF', "EOF", \EOF, E"OF") is safe; its closing line is the unquoted word. Text after an unquoted #
      that starts a word is a comment. examples/ is not scanned.

Each bundle is copied into the scratch folder from the descriptor that was hashed, and git is only ever given those
copies. git runs offline in a scratch bare repository: an allow-list of read-only subcommands, a scrubbed environment
with HOME and XDG_CONFIG_HOME in the scratch folder, protocol.allow=never, core.hooksPath=os.devnull and a timeout.

Everything below FOLDER is reached from one directory descriptor, component by component, with O_NOFOLLOW and
O_NONBLOCK, and every opened descriptor is judged by fstat: a path can never leave the folder and a FIFO never
blocks. A top-level examples/ folder is still checked by L1.

Exit codes: 0 clean; 1 refused, with every finding listed (rule, path, reason): every failure that comes from the
stage's content is a finding, a git call that runs out its time included; 2 usage or tool error only: bad arguments,
no git or git older than 2.20, FOLDER cannot be opened as a directory, the scratch folder cannot be made, Python
older than 3.10, a system without POSIX directory descriptors (os.O_DIRECTORY, os.O_NOFOLLOW, os.O_NONBLOCK and
dir_fd; Windows): the module loads there, and the lint refuses before it opens anything.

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
import signal
import stat
import subprocess
import tempfile
from collections import namedtuple

EXIT_CLEAN, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2
#: Files are hashed in blocks of this size, never read whole (review_workflow.py BUNDLE_BLOCK_BYTES).
BLOCK_BYTES = 1024 * 1024
SUMS_MAX_BYTES = 1024 * 1024
BRIEF_MAX_BYTES = 1024 * 1024
SH_MAX_BYTES = 1024 * 1024
WALK_MAX_DEPTH = 8
WALK_MAX_ENTRIES = 10000
SUMS_NAMES = ('SHA256SUMS', 'SHA256SUMS.stage')
EXAMPLES = 'examples'
NOT_REGULAR = 'not a regular file'
SUMS_LINE = re.compile(r'^([0-9a-fA-F]{64}) ([ *])(.*)$')
DRIVE_LETTER = re.compile(r'^[A-Za-z]:')
#: POSIX-only flags are read with getattr, so the module loads where they are missing (Windows, W-01); there
#: posix_gaps() names them and lint() refuses with exit 2 before it opens anything.
_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
#: Read once at import, so a test that wraps os.open later does not change what the platform offers.
_NO_DIR_FD = tuple('dir_fd for os.' + name for name, call in (('open', os.open), ('stat', os.stat))
                   if call not in os.supports_dir_fd)
#: The FOLDER itself, and each folder of a path opened component by component.
DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _NONBLOCK | _CLOEXEC
#: A subfolder met during the walk.
WALK_DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _NONBLOCK | _CLOEXEC
#: A file: never through a symlink, and never blocking on a FIFO swapped in after the walk looked.
FILE_FLAGS = os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _CLOEXEC
COPY_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
#: review_workflow.py BUNDLE_MAX_BYTES. A test may lower the caps, never raise them.
BUNDLE_MAX_BYTES = 2 * 1024 ** 3
HEADER_LINE_MAX_BYTES = 4096
HEADER_MAX_BYTES = 1024 * 1024
#: Anchored, the newline included: review_workflow.py BUNDLE_SIGNATURE (.match) also takes '# v2 git bundleJUNK'.
SIGNATURES = {b'# v2 git bundle\n': 2, b'# v3 git bundle\n': 3}
SHA_LENGTH = {'sha1': 40, 'sha256': 64}
HEX_SHA = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
REF_CHARS = re.compile(r'^[A-Za-z0-9._/-]+$')
#: review_workflow.py BUNDLE_GIT_TIMEOUT: every git call is bounded, and running out is a finding.
GIT_TIMEOUT = 60
#: The only git subcommands the runner builds. No fetch, clone, ls-remote or remote; no ref is written.
ALLOWED_GIT = frozenset(['--version', 'init', 'bundle', 'cat-file', 'merge-base', 'rev-list', 'fsck'])
GitResult = namedtuple('GitResult', 'code out err timed_out')
MIN_GIT = (2, 20)
GIT_VERSION_RE = re.compile(r'^git version (\d+)\.(\d+)')
#: The kinds whose brief carries a head (head-sha, head-bundle, branch, commits-on-base).
HEAD_KINDS = ('build', 'review', 'delta-review')
KINDS = ('plan', 'build', 'review', 'delta-review', 'answer')
HALF_KINDS = ('review', 'delta-review')
PROPERTY_KINDS = ('build', 'delta-review')
HEAD_FIELDS = ('head-sha', 'head-bundle', 'branch', 'commits-on-base')
#: Vendor tokens, compared case-blind (plan Q14).
VENDORS = ('claude', 'gemini', 'codex')
#: Lanes of these vendors cannot open any socket, loopback included (triage row 2026-12-18T23:49:57Z).
NO_SOCKET_VENDORS = frozenset(['codex'])
KNOWN_KEYS = ('task', 'kind', 'due', 'base-sha', 'base-bundle', 'head-sha', 'head-bundle', 'branch', 'commits-on-base',
              'builder-vendor', 'security', 'vendor-halves', 'needs-loopback', 'runs-from', 'binding-inputs',
              'property')
UNDEFINED_TERM = 'Undefined term rule: if a term is unclear to you, write it as a QUESTION'
HALF_LINE = re.compile(r'^(\S+) \(([^()]+)\): (.+); sockets: (yes|no)$')
PROPERTY_LINE = re.compile(r'^(P\d+): (.+); mutant: (\S+)$')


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
        self.l1_refused = set()     # listed files L1 refused (digest, open)
        self.bundles = {}           # relative path -> Bundle, for every stage bundle whose header passed
        self.l4_refused = set()     # stage bundles whose header or size was refused
        self.brief_rel = None
        self.brief_text = None
        self.copies = 0

    def copy_path(self):
        self.copies += 1
        return os.path.join(self.scratch, 'copies', 'b%04d.bundle' % self.copies)


class Bundle:
    def __init__(self, rel, copy, header):
        self.rel = rel
        self.copy = copy
        self.version = header['version']
        self.algo = header['algo']
        self.prereqs = header['prereqs']
        self.heads = header['heads']
        self.loaded = False


def is_stage_bundle(rel):
    """A *.bundle of the stage; examples/ is not loaded or checked as a bundle (L4)."""
    return rel.endswith('.bundle') and not (rel == EXAMPLES or rel.startswith(EXAMPLES + '/'))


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
            handle, info = open_listed(stage.root_fd, rel, found)
        except Refused as refused:
            report.find('L1', rel, str(refused))
            stage.l1_refused.add(rel)
            continue
        bundle = is_stage_bundle(rel)
        copy = None
        try:
            if bundle and info.st_size > BUNDLE_MAX_BYTES:
                report.find('L4', rel, 'larger than the %d-byte bundle cap (%d bytes): not hashed or loaded'
                            % (BUNDLE_MAX_BYTES, info.st_size))
                stage.l4_refused.add(rel)
                continue
            if bundle:
                copy = stage.copy_path()
            try:
                actual, head = hash_and_copy(handle, copy, BUNDLE_MAX_BYTES if bundle else None)
            except OverCap as over:
                report.find('L4', rel, 'grew past the %d-byte bundle cap while it was read (more than %d bytes; %d '
                            'at its size check): not loaded' % (BUNDLE_MAX_BYTES, over.read, info.st_size))
                stage.l4_refused.add(rel)
                discard(copy)
                continue
        finally:
            os.close(handle)
        if actual != digest:
            report.find('L1', rel, 'digest does not match the sums file (line %d)' % number)
            stage.l1_refused.add(rel)
            discard(copy)
            continue
        stage.checked.add(rel)
        if bundle:
            header, reason = parse_header(head)
            if reason:
                report.find('L4', rel, reason)
                stage.l4_refused.add(rel)
                discard(copy)
            else:
                stage.bundles[rel] = Bundle(rel, copy, header)
    listed = set(rel for _, _, rel in stage.entries)
    for rel in sorted(found.regular):
        if rel != stage.sums_name and rel not in listed:
            report.find('L1', rel, 'not listed in the sums file')
            stage.l1_refused.add(rel)


class OverCap(Exception):
    """The running total of a read passed its cap: the file grew after its size was checked (F3.2)."""

    def __init__(self, read):
        super().__init__(read)
        self.read = read


def hash_and_copy(handle, copy, cap=None):
    """(sha256 hex digest, the first HEADER_MAX_BYTES bytes) of the descriptor, read in blocks; with ``copy``, the same
    bytes are written there, so git later reads exactly the bytes that were hashed. With ``cap``, OverCap is raised as
    soon as more than ``cap`` bytes are read, before they are written: a file that grows is never copied past it."""
    digest = hashlib.sha256()
    head = b''
    total = 0
    out = None
    if copy is not None:
        out = os.open(copy, COPY_FLAGS, 0o600)
    try:
        while True:
            block = os.read(handle, BLOCK_BYTES)
            if not block:
                break
            total += len(block)
            if cap is not None and total > cap:
                raise OverCap(total)
            digest.update(block)
            head += block[:max(0, HEADER_MAX_BYTES - len(head))]
            if out is not None:
                view = memoryview(block)
                while view:
                    view = view[os.write(out, view):]
    finally:
        if out is not None:
            os.close(out)
    return digest.hexdigest(), head


def discard(copy):
    if copy is not None:
        try:
            os.unlink(copy)
        except OSError:
            pass


def ref_name_problem(ref):
    """Why an advertised ref name is refused, or None. Names are only read and compared, never written."""
    if ref == 'HEAD':
        return None
    if not (ref.startswith('refs/heads/') or ref.startswith('refs/tags/')):
        return 'not HEAD, refs/heads/... or refs/tags/...'
    if not REF_CHARS.match(ref):
        return 'a character outside [A-Za-z0-9._/-]'
    if '..' in ref or '//' in ref or ref.endswith('/') or ref.endswith('.'):
        return 'a "..", a "//", or a trailing "/" or "."'
    for component in ref.split('/'):
        if component.startswith('.') or component.endswith('.lock'):
            return 'a component starting with "." or ending ".lock"'
    return None


def parse_header(head):
    """(header, None), or (None, reason) for a bundle whose header is refused. ``head`` holds at most
    HEADER_MAX_BYTES bytes of the file."""
    end = head.find(b'\n')
    first = head[:end + 1] if end >= 0 else head
    if first not in SIGNATURES:
        return None, 'not a git bundle: the first line is not exactly "# v2 git bundle" or "# v3 git bundle"'
    version = SIGNATURES[first]
    algo = 'sha1'
    prereqs, heads = [], []
    pos = len(first)
    while True:
        end = head.find(b'\n', pos)
        if end < 0:
            if len(head) - pos > HEADER_LINE_MAX_BYTES:
                return None, 'a header line is longer than %d bytes' % HEADER_LINE_MAX_BYTES
            if len(head) >= HEADER_MAX_BYTES:
                return None, 'header not terminated within the %d-byte header cap' % HEADER_MAX_BYTES
            return None, 'header not terminated: no blank line before the end of the file'
        if end + 1 - pos > HEADER_LINE_MAX_BYTES:
            return None, 'a header line is longer than %d bytes' % HEADER_LINE_MAX_BYTES
        raw = head[pos:end]
        pos = end + 1
        if raw == b'':
            break
        try:
            line = raw.decode('ascii')
        except UnicodeDecodeError:
            return None, 'a header line is not ASCII'
        if line.startswith('@'):
            if version != 3 or prereqs or heads:
                return None, 'a capability line where none may stand'
            if line.startswith('@filter='):
                return None, 'a partial bundle (@filter): its objects are incomplete by design'
            if line in ('@object-format=sha1', '@object-format=sha256'):
                algo = line.partition('=')[2]
                continue
            return None, 'an unknown capability %r' % line[:80]
        if line.startswith('-'):
            sha = line[1:].partition(' ')[0]
            if not _is_sha(sha, algo):
                return None, 'a prerequisite line whose sha is not %d hex digits' % SHA_LENGTH[algo]
            prereqs.append(sha)
            continue
        sha, blank, ref = line.partition(' ')
        if not _is_sha(sha, algo):
            return None, 'a head line whose sha is not %d hex digits' % SHA_LENGTH[algo]
        problem = ref_name_problem(ref) if blank else 'no ref name'
        if problem:
            return None, 'advertised ref name %r refused: %s' % (ref[:200], problem)
        heads.append((sha, ref))
    if not heads:
        return None, 'the bundle advertises no head'
    return {'version': version, 'algo': algo, 'prereqs': prereqs, 'heads': heads}, None


def _is_sha(text, algo):
    return len(text) == SHA_LENGTH[algo] and all(ch in '0123456789abcdef' for ch in text)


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


FENCE_OPEN = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
FENCE_CLOSE = re.compile(r'^ {0,3}(`{3,}|~{3,})[ \t]*$')
FIELD_LINE = re.compile(r'^([A-Za-z0-9-]+):(.*)$')
LIST_KEYS = ('vendor-halves', 'binding-inputs', 'property')


def fences(text):
    """The fenced blocks of a Markdown text, and the lines outside any fence.

    A fence opens on a line of at most 3 spaces then at least three backticks or three tildes; the rest of the line
    is its info string (a backtick fence's info string holds no backtick). It closes on a line of the same character,
    at least as long, with nothing else but blanks; an unclosed fence runs to the end of the text. Returns
    (blocks, outside): each block is {'line': opening line number, 'info': info string, 'body': [(number, text)]}."""
    blocks, outside = [], []
    current = None
    for number, line in enumerate(text.split('\n'), 1):
        if current is None:
            match = FENCE_OPEN.match(line)
            if match and not (match.group(1)[0] == '`' and '`' in match.group(2)):
                current = {'line': number, 'info': match.group(2).strip(), 'body': [],
                           'char': match.group(1)[0], 'width': len(match.group(1))}
                blocks.append(current)
            else:
                outside.append((number, line))
            continue
        match = FENCE_CLOSE.match(line)
        if match and match.group(1)[0] == current['char'] and len(match.group(1)) >= current['width']:
            current = None
            continue
        current['body'].append((number, line))
    return blocks, outside


def parse_brief(text):
    """L2 over a brief's text: (fields, findings). ``fields`` holds the brief-v2 block's values (a list for each list
    key), or None when there is no single block; each finding is (rule, reason). Path presence (L2.10) needs the
    stage and is checked by check_brief."""
    findings = []

    def find(reason):
        findings.append(('L2', reason))

    blocks, outside = fences(text)
    blocks = [block for block in blocks if block['info'] == 'brief-v2']
    fields = None
    if not blocks:
        find('no brief-v2 block: the brief needs one (templates/BRIEF.md)')
    elif len(blocks) > 1:
        find('more than one brief-v2 block (lines %s)' % ', '.join(str(block['line']) for block in blocks))
    else:
        fields = _block_fields(blocks[0], find)
        _field_rules(fields, find)
    # L2.12, outside any fence.
    if not any(_undefined_term_line(line) for _, line in outside):
        find('the canonical "%s" line is missing (outside any fence; bold and a list marker are allowed)'
             % UNDEFINED_TERM)
    return fields, findings


def _undefined_term_line(line):
    text = line.replace('**', '').lstrip()
    if text.startswith('- '):
        text = text[2:].lstrip()
    return text.startswith(UNDEFINED_TERM)


def _block_fields(block, find):
    fields = {}
    for number, line in block['body']:
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        match = FIELD_LINE.match(stripped)
        if not match:
            find('line %d of the brief is not a key: value line' % number)
            continue
        key, value = match.group(1), match.group(2).strip()
        if key not in KNOWN_KEYS:
            find('unknown key %r (line %d)' % (key, number))
            continue
        if not value:
            find('%s has an empty value (line %d)' % (key, number))
            continue
        if key in LIST_KEYS:
            fields.setdefault(key, []).append(value)
        elif key in fields:
            find('%s appears more than once (line %d)' % (key, number))
        else:
            fields[key] = value
    return fields


def _bundle_field_problem(value):
    try:
        contained(value)
    except Refused as refused:
        return str(refused)
    if not value.endswith('.bundle'):
        return 'does not name a .bundle'
    return None


def _field_rules(fields, find):
    """L2.1-L2.11 over the block's fields."""
    kind = fields.get('kind')
    # L2.1
    if 'task' not in fields:
        find('task is missing')
    # L2.2
    if 'kind' not in fields:
        find('kind is missing')
    elif kind not in KINDS:
        find('kind %r is not one of %s' % (kind, ', '.join(KINDS)))
    # L2.3
    for key in ('base-sha', 'base-bundle'):
        if key not in fields:
            find('%s is missing' % key)
    # L2.4
    if kind in HEAD_KINDS:
        for key in HEAD_FIELDS:
            if key not in fields:
                find('%s is missing (required for kind %s)' % (key, kind))
    for key in ('base-sha', 'head-sha'):
        if key in fields and not HEX_SHA.match(fields[key]):
            find('%s is not a full lower-case sha (40 or 64 hex digits): %r' % (key, fields[key][:80]))
    for key in ('base-bundle', 'head-bundle'):
        problem = _bundle_field_problem(fields[key]) if key in fields else None
        if problem:
            find('%s %r: %s' % (key, shown(fields[key][:200]), problem))
    if 'commits-on-base' in fields and not fields['commits-on-base'].isdigit():
        find('commits-on-base is not a whole number: %r' % fields['commits-on-base'][:80])
    if 'branch' in fields:
        branch = fields['branch']
        problem = ref_name_problem(branch if branch.startswith('refs/heads/') else 'refs/heads/' + branch)
        if problem:
            find('branch %r: %s' % (shown(branch[:200]), problem))
    # L2.5, L2.6
    builder = fields.get('builder-vendor', '').lower()
    if 'builder-vendor' not in fields:
        find('builder-vendor is missing')
    elif builder not in VENDORS:
        find('builder-vendor %r is not one of %s' % (fields['builder-vendor'][:80], ', '.join(VENDORS)))
    if 'security' not in fields:
        find('security is missing')
    elif fields['security'] not in ('yes', 'no'):
        find('security is "yes" or "no", not %r' % fields['security'][:80])
    # L2.7
    halves = []
    for value in fields.get('vendor-halves', []):
        match = HALF_LINE.match(value)
        if not match:
            find('vendor-halves %r is not "<vendor> (<lane>): <part>; sockets: yes|no"' % value[:200])
            continue
        vendor = match.group(1).lower()
        if vendor not in VENDORS:
            find('vendor-halves %r: %r is not one of %s' % (value[:200], match.group(1), ', '.join(VENDORS)))
            continue
        halves.append((vendor, match.group(4) == 'yes', value))
    for vendor, _, value in halves:
        if vendor == builder:
            find('vendor-halves %r is of the builder\'s vendor (%s)' % (value[:200], builder))
    if kind in HALF_KINDS:
        if 'vendor-halves' not in fields:
            find('vendor-halves is missing (required for kind %s)' % kind)
        if fields.get('security') == 'yes' and len(set(vendor for vendor, _, _ in halves)) < 2:
            find('security: yes needs halves of at least two vendors')
    # L2.8
    loopback = fields.get('needs-loopback')
    if 'needs-loopback' not in fields:
        find('needs-loopback is missing')
    elif not (loopback == 'no' or (loopback.startswith('yes:') and loopback[4:].strip())):
        find('needs-loopback is "no" or "yes: <modules>", not %r' % loopback[:200])
    elif loopback != 'no' and kind in HALF_KINDS and not any(sockets for _, sockets, _ in halves):
        find('needs-loopback: yes needs a vendor half that says sockets: yes')
    for vendor, sockets, value in halves:
        if sockets and vendor in NO_SOCKET_VENDORS:
            find('vendor-halves %r: a %s lane cannot open sockets (triage row 2026-12-18T23:49:57Z)'
                 % (value[:200], vendor))
    # L2.9
    if 'runs-from' not in fields:
        find('runs-from is missing')
    # L2.10, the syntax part
    if 'binding-inputs' not in fields:
        find('binding-inputs is missing')
    for value in fields.get('binding-inputs', []):
        try:
            contained(value)
        except Refused as refused:
            find('binding-inputs %r: %s' % (shown(value[:200]), refused))
    # L2.11
    if kind in PROPERTY_KINDS and 'property' not in fields:
        find('property is missing: kind %s needs at least one "P<n>: <property>; mutant: <id>" line' % kind)
    seen = set()
    for value in fields.get('property', []):
        match = PROPERTY_LINE.match(value)
        if not match or value.count('mutant:') != 1:
            find('property %r is not "P<n>: <property>; mutant: <id>" with exactly one mutant' % value[:200])
            continue
        if match.group(1) in seen:
            find('property %s appears more than once' % match.group(1))
        seen.add(match.group(1))


def check_brief(stage):
    """L2 over the stage's brief; returns the block's fields (None without a single block)."""
    fields, findings = parse_brief(stage.brief_text)
    for rule, reason in findings:
        stage.report.find(rule, stage.brief_rel, reason)
    if fields is None:
        return None
    listed = set(rel for _, _, rel in stage.entries)
    for value in fields.get('binding-inputs', []):
        try:
            rel = contained(value)
        except Refused:
            continue
        if rel not in stage.walk.regular or rel not in listed or stage.walk.is_flagged(rel):
            stage.report.find('L2', stage.brief_rel, 'binding input %s is not a listed regular file of the stage'
                              % shown(rel))
    return fields


def scrubbed_env(home):
    """The caller's environment minus every GIT_* variable (tools/stack_trial.py scrubbed_env), plus HOME and
    XDG_CONFIG_HOME in the scratch folder: before git 2.32 there is no GIT_CONFIG_GLOBAL, and only an empty HOME keeps
    a user's ~/.gitconfig out."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1',
               LC_ALL='C')
    env.update(HOME=home, XDG_CONFIG_HOME=home)
    return env


def _execute(command, env, cwd, timeout):
    """Run ``command`` in a new session; on timeout the whole process group is killed. Never raises."""
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, cwd=cwd, start_new_session=True)
    except (OSError, ValueError) as error:
        return GitResult(None, b'', str(error).encode(), False)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = proc.communicate()
        return GitResult(None, out, err, True)
    return GitResult(proc.returncode, out, err, False)


class Git:
    """git as argument lists, in the scratch folder, offline, on the allow-list, bounded by GIT_TIMEOUT."""

    def __init__(self, scratch, report):
        self.scratch = scratch
        self.report = report
        self.repo = os.path.join(scratch, 'repo')
        self.home = os.path.join(scratch, 'home')
        os.mkdir(self.home, 0o700)

    def run(self, args, rule=None, path=None):
        if args[0] not in ALLOWED_GIT or (args[0] == 'bundle' and list(args[1:2]) != ['unbundle']):
            raise ToolError('git %s is not on the lint\'s allow-list' % ' '.join(args[:2]))
        command = ['git', '--no-replace-objects', '-c', 'protocol.allow=never', '-c', 'core.hooksPath=' + os.devnull]
        if args[0] not in ('--version', 'init'):
            command.append('--git-dir=' + self.repo)
        command.extend(args)
        result = _execute(command, scrubbed_env(self.home), self.scratch, GIT_TIMEOUT)
        if result.timed_out and rule is not None:
            self.report.find(rule, path, 'git %s ran out its %s s time limit' % (' '.join(args[:2]), GIT_TIMEOUT))
        return result

    def init(self):
        result = self.run(['init', '--bare', '--quiet', '--template=', self.repo])
        if result.code != 0:
            raise ToolError('git init of the scratch repository failed: %s' % _first_line(result.err))

    def is_commit(self, sha, rule, path):
        return self.run(['cat-file', '-e', sha + '^{commit}'], rule, path).code == 0

    def is_ancestor(self, older, newer, rule, path):
        return self.run(['merge-base', '--is-ancestor', older, newer], rule, path).code == 0


def check_version(git):
    """The git version line, or ToolError (exit 2) for no git or one older than 2.20. Runs before any bundle is read
    by git."""
    result = git.run(['--version'])
    match = GIT_VERSION_RE.match(result.out.decode('utf-8', 'replace')) if result.code == 0 else None
    if not match:
        raise ToolError('stage_lint.py needs git %d.%d or newer, and no usable git was found; nothing was checked'
                        % MIN_GIT)
    if (int(match.group(1)), int(match.group(2))) < MIN_GIT:
        raise ToolError('stage_lint.py needs git %d.%d or newer; found %s; nothing was checked'
                        % (MIN_GIT[0], MIN_GIT[1], _first_line(result.out)))
    return _first_line(result.out)


def _first_line(data):
    text = data.decode('utf-8', 'replace').strip()
    return shown(text.splitlines()[0][:300]) if text else '(no message)'


def unbundle(stage, git, bundle):
    result = git.run(['bundle', 'unbundle', bundle.copy], 'L4', bundle.rel)
    if result.timed_out:
        return
    if result.code != 0:
        stage.report.find('L4', bundle.rel, 'git bundle unbundle failed (a truncated or corrupt bundle?): %s'
                          % _first_line(result.err))
        return
    bundle.loaded = True


def load_bundles(stage, git):
    """L4: load every stage bundle, by passes in path order. A bundle is tried only when each of its prerequisites is
    already a commit in the scratch repository, so a full bundle is always tried first and git never sees a bundle the
    stage cannot resolve; passes repeat until one adds nothing. What is left is refused, naming each missing
    prerequisite. Then a thin bundle whose heads add no commit beyond its prerequisites is prerequisite-only."""
    report = stage.report
    pending = [stage.bundles[rel] for rel in sorted(stage.bundles)]
    while pending:
        progress = False
        for bundle in list(pending):
            if all(git.is_commit(sha, 'L4', bundle.rel) for sha in bundle.prereqs):
                pending.remove(bundle)
                unbundle(stage, git, bundle)
                progress = True
        if not progress:
            break
    for bundle in pending:
        for sha in bundle.prereqs:
            if not git.is_commit(sha, 'L4', bundle.rel):
                report.find('L4', bundle.rel, 'prerequisite %s is not in any bundle of this stage' % sha)
    for rel in sorted(stage.bundles):
        bundle = stage.bundles[rel]
        if not bundle.loaded or not bundle.prereqs:
            continue
        result = git.run(['rev-list', '--count'] + [sha for sha, _ in bundle.heads] + ['--not'] + bundle.prereqs,
                         'L4', rel)
        if result.timed_out:
            continue
        count = result.out.decode('ascii', 'replace').strip()
        if result.code != 0 or not count.isdigit():
            report.find('L4', rel, 'git rev-list over its heads failed: %s' % _first_line(result.err))
        elif int(count) == 0:
            report.find('L4', rel, 'prerequisite-only: its heads add no commit beyond its prerequisites')


def bundle_named(stage, fields, key, rule):
    """The stage Bundle a brief field names, or None (with a finding or a note saying why)."""
    name = fields.get(key)
    if not isinstance(name, str) or not name:
        return None
    try:
        rel = contained(name)
    except Refused as refused:
        stage.report.find(rule, shown(name), '%s (%s)' % (refused, key))
        return None
    if stage.walk.is_flagged(rel) or rel in stage.l1_refused:
        stage.report.note(rel, 'not checked: refused by L1')
        return None
    if rel in stage.l4_refused:
        stage.report.note(rel, 'not checked: refused by L4')
        return None
    bundle = stage.bundles.get(rel)
    if bundle is None:
        stage.report.find(rule, rel, '%s is not a bundle of this stage (a listed, regular *.bundle)' % key)
    return bundle


def check_base(stage, git, fields):
    """L3: base-bundle is full, and base-sha is a commit reachable from one of its heads (equal included)."""
    bundle = bundle_named(stage, fields, 'base-bundle', 'L3')
    if bundle is None:
        return
    report = stage.report
    if bundle.prereqs:
        report.find('L3', bundle.rel, 'base-bundle has prerequisites: the base bundle must be full')
    sha = fields.get('base-sha')
    if not bundle.loaded or not isinstance(sha, str) or not HEX_SHA.match(sha):
        return
    if not git.is_commit(sha, 'L3', bundle.rel):
        report.find('L3', bundle.rel, 'base-sha %s is not a commit in the stage\'s bundles' % sha)
        return
    if not any(git.is_ancestor(sha, head, 'L3', bundle.rel) for head, _ in bundle.heads):
        report.find('L3', bundle.rel, 'base-sha %s is not reachable from any head that base-bundle advertises' % sha)


def check_chain(stage, git, fields):
    """L5. (e) fsck --connectivity-only over every advertised head of every loaded bundle, for every kind: unbundle
    writes no ref, so fsck with no object argument would check nothing. (a)-(d) for the kinds with a head."""
    report = stage.report
    heads = []
    for rel in sorted(stage.bundles):
        bundle = stage.bundles[rel]
        if bundle.loaded:
            for sha, _ in bundle.heads:
                if sha not in heads:
                    heads.append(sha)
    if heads:
        result = git.run(['fsck', '--connectivity-only', '--no-dangling'] + heads, 'L5', '.')
        if not result.timed_out and result.code != 0:
            report.find('L5', '.', 'git fsck --connectivity-only failed: the objects do not check out: %s'
                        % _first_line(result.err or result.out))
    if fields is None or fields.get('kind') not in HEAD_KINDS:
        return
    bundle = bundle_named(stage, fields, 'head-bundle', 'L5')
    base, head, branch = fields.get('base-sha'), fields.get('head-sha'), fields.get('branch')
    if bundle is None or not bundle.loaded:
        return
    if not all(isinstance(sha, str) and HEX_SHA.match(sha) for sha in (base, head)) or not isinstance(branch, str):
        return
    rel = bundle.rel
    for key, sha in (('base-sha', base), ('head-sha', head)):
        if not git.is_commit(sha, 'L5', rel):
            report.find('L5', rel, '%s %s is not a commit in the stage\'s bundles' % (key, sha))
            return
    ref = branch if branch.startswith('refs/heads/') else 'refs/heads/' + branch
    if (head, ref) not in bundle.heads:
        report.find('L5', rel, 'head-bundle does not advertise head-sha %s under %s' % (head, shown(ref)))
    if not git.is_ancestor(base, head, 'L5', rel):
        report.find('L5', rel, 'base-sha %s is not an ancestor of head-sha %s' % (base, head))
        return
    result = git.run(['rev-list', '--count', '%s..%s' % (base, head)], 'L5', rel)
    count = result.out.decode('ascii', 'replace').strip()
    commits = fields.get('commits-on-base')
    if result.timed_out:
        return
    if result.code != 0 or not count.isdigit():
        report.find('L5', rel, 'git rev-list --count failed: %s' % _first_line(result.err))
    elif isinstance(commits, str) and commits.isdigit() and int(count) != int(commits):
        report.find('L5', rel, '%s commits on base from %s to %s; commits-on-base says %s' % (count, base, head, commits))


def check_bundles(stage, git, fields):
    if not stage.bundles:
        if fields is not None:
            bundle_named(stage, fields, 'base-bundle', 'L3')
        return
    git.init()
    load_bundles(stage, git)
    if fields is not None:
        check_base(stage, git, fields)
    check_chain(stage, git, fields)


SHELL_INFOS = ('', 'sh', 'bash')
#: A heredoc word ends at a blank or a shell metacharacter, and # starts a comment only at the start of a word.
WORD_END = ' \t;|&<>()'


def is_examples(rel):
    return rel == EXAMPLES or rel.startswith(EXAMPLES + '/')


def _read_word(line, j):
    """The heredoc delimiter word that starts at ``j``: (unquoted word, the word as written, quoted?, end)."""
    out = []
    quoted = False
    start, n = j, len(line)
    while j < n:
        ch = line[j]
        if ch in WORD_END:
            break
        if ch == '\\':
            quoted = True
            out.append(line[j + 1:j + 2])
            j += 2
            continue
        if ch in '\'"':
            quoted = True
            close = line.find(ch, j + 1)
            if close < 0:
                out.append(line[j + 1:])
                j = n
                break
            out.append(line[j + 1:close])
            j = close + 1
            continue
        out.append(ch)
        j += 1
    return ''.join(out), line[start:j], quoted, j


def heredocs_opened(line):
    """The heredocs one line of shell opens, outside quotes and comments: [(word, written, quoted, strip_tabs)].
    <<< (a here-string) is none, and a word that starts with a digit is none (arithmetic such as $((1 << 2)))."""
    found = []
    quote = None
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == '\\':
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch == '\\':
            i += 2
            continue
        if ch in '\'"':
            quote = ch
            i += 1
            continue
        if ch == '#' and (i == 0 or line[i - 1] in WORD_END):
            break
        if line.startswith('<<<', i):
            i += 3
            continue
        if line.startswith('<<', i):
            if line.startswith('<<-', i):
                strip_tabs, j = True, i + 3
            else:
                strip_tabs, j = False, i + 2
            while j < n and line[j] in ' \t':
                j += 1
            word, written, quoted, i = _read_word(line, j)
            if word and not written[0].isdigit():
                found.append((word, written, quoted, strip_tabs))
            continue
        i += 1
    return found


def heredoc_hazards(lines):
    """[(line number, word)] of each unquoted heredoc whose body holds $ or a backtick. ``lines`` is
    [(number, text)]; a body runs to the first line equal to the unquoted word (leading tabs removed for <<-), or
    to the end of the lines. Several heredocs on one line take their bodies in order."""
    hazards = []
    index = 0
    while index < len(lines):
        number, line = lines[index]
        index += 1
        for word, written, quoted, strip_tabs in heredocs_opened(line):
            body = []
            while index < len(lines):
                text = lines[index][1]
                index += 1
                candidate = text.lstrip('\t') if strip_tabs else text
                if candidate == word:
                    break
                body.append(text)
            if not quoted and any('$' in text or '`' in text for text in body):
                hazards.append((number, word))
    return hazards


def _hazard(stage, rel, number, word):
    stage.report.find('L6', rel, "unquoted heredoc delimiter %s (line %d): its body holds $, a backtick or $(; "
                                 "quote it (<<'%s') and pass values in another way" % (shown(word), number, shown(word)))


def check_heredocs(stage):
    """L6 over the brief's shell fences and every *.sh file L1 passed; examples/ is not scanned."""
    if stage.brief_text is not None and not is_examples(stage.brief_rel):
        for block in fences(stage.brief_text)[0]:
            if block['info'].lower() in SHELL_INFOS:
                for number, word in heredoc_hazards(block['body']):
                    _hazard(stage, stage.brief_rel, number, word)
    for rel in sorted(stage.checked):
        if not rel.endswith('.sh') or is_examples(rel):
            continue
        try:
            handle, _ = open_listed(stage.root_fd, rel, stage.walk)
        except Refused as refused:
            stage.report.find('L6', rel, str(refused))
            continue
        try:
            data = read_small(handle, SH_MAX_BYTES)
        finally:
            os.close(handle)
        if data is None:
            stage.report.find('L6', rel, 'longer than %d bytes: not scanned' % SH_MAX_BYTES)
            continue
        lines = list(enumerate(data.decode('utf-8', 'replace').split('\n'), 1))
        for number, word in heredoc_hazards(lines):
            _hazard(stage, rel, number, word)


def _clear_and_retry(function, path, _info):
    try:
        os.chmod(path, stat.S_IRWXU)
        function(path)
    except OSError:
        pass


def posix_gaps():
    """What this system lacks of the POSIX directory descriptors the lint keeps every path inside FOLDER with: the
    O_DIRECTORY, O_NOFOLLOW and O_NONBLOCK flags, and dir_fd for os.open and os.stat. Windows lacks them all."""
    gaps = ['os.' + name for name, flag in (('O_DIRECTORY', _DIRECTORY), ('O_NOFOLLOW', _NOFOLLOW),
                                            ('O_NONBLOCK', _NONBLOCK)) if not flag]
    gaps.extend(_NO_DIR_FD)
    return gaps


def lint(folder, brief=None):
    """Run every rule over FOLDER; returns the Report. Raises ToolError for exit 2."""
    gaps = posix_gaps()
    if gaps:
        raise ToolError('this system lacks %s, the POSIX directory descriptors that keep every path inside the folder '
                        '(Windows has none of them); nothing was checked' % ', '.join(gaps))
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
            os.mkdir(os.path.join(scratch, 'copies'), 0o700)
            git = Git(scratch, report)
            check_version(git)
            stage.walk = walk(root_fd, report)
            read_sums(stage)
            check_entries(stage)
            choose_brief(stage, brief)
            fields = check_brief(stage) if stage.brief_text is not None else None
            check_bundles(stage, git, fields)
            check_heredocs(stage)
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
