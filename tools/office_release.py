#!/usr/bin/env python3
"""Build, install and roll back an offline, unprivileged Orchestra release.

The installer uses only Python 3.6 standard library on the target host. The
installed service uses the separately bundled Python 3.10+ interpreter.

Linux only: install, activate, rollback and verify switch releases by renaming the
`current` and `previous` symlinks, which Windows does not do. `check-interfaces` and
`register-installed` run anywhere (kittrial-5bb.618).
"""
import argparse
import errno
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from contextlib import ExitStack, contextmanager
from pathlib import Path

try:
    import interfaces_manifest      # kittrial-5bb.618: published beside this tool (docs/OFFICE_SERVICE.md)
except ImportError:
    interfaces_manifest = None


ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$')


def plain(error):
    """What went wrong in words, on one line (kittrial-rzpl): for an OSError the file and the system's text, never the
    bare error number."""
    if isinstance(error, OSError) and error.strerror:
        what = getattr(error, 'filename', None)
        said = '%s%s' % ('cannot use %s: ' % what if what else '', error.strerror)
    else:
        said = str(error)
    return ' '.join(said.split()) or type(error).__name__


#: What reading a damaged archive raises, beside OSError.
DAMAGED = (tarfile.TarError, EOFError, zlib.error)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def member(name, payload):
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mode = 0o644
    return info


def _safe_path(raw):
    if not isinstance(raw, str):
        raise ValueError('Unsafe archive path, no text: %.80r' % (raw,))
    if not raw or raw.startswith('/') or '\\' in raw:
        raise ValueError('Unsafe archive path: ' + raw)
    parts = []
    for part in raw.split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            if not parts:
                raise ValueError('Archive path escapes extraction root: ' + raw)
            parts.pop()
        else:
            parts.append(part)
    if not parts:
        raise ValueError('Empty archive path')
    return Path(*parts)


def safe_extract(data, destination):
    """Extract a digest-verified tar; refuse special files and escaping links."""
    destination = Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    root = destination
    def inside(path):
        return os.path.commonpath((str(root), str(path.resolve()))) == str(root)
    def safe_parent(path):
        parent = path.parent
        if not inside(parent):
            raise ValueError('Archive parent escapes extraction root: ' + str(path))
        while parent != destination:
            if parent.is_symlink():
                raise ValueError('Archive member traverses a symlink: ' + str(path))
            parent = parent.parent
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:*') as archive:
        for item in archive:
            relative = _safe_path(item.name)
            target = destination/relative
            safe_parent(target)
            if target.is_symlink() or (target.exists() and not item.isdir()):
                raise ValueError('Duplicate or linked archive member: ' + item.name)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif item.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as source, open(target, 'wb') as output:
                    shutil.copyfileobj(source, output)
                target.chmod(item.mode & 0o755)
            elif item.issym():
                if item.linkname.startswith('/'):
                    raise ValueError('Absolute archive symlink: ' + item.name)
                link = target.parent/item.linkname
                if not inside(link):
                    raise ValueError('Archive symlink escapes extraction root: ' + item.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(item.linkname)
            elif item.islnk():
                source = destination/_safe_path(item.linkname)
                if not inside(source) or source.is_symlink() or not source.is_file():
                    raise ValueError('Archive hard link target missing: ' + item.linkname)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(str(source), str(target))
            else:
                raise ValueError('Unsupported archive member: ' + item.name)
    # A link whose textual target did not exist yet was only judged lexically when it
    # was inserted; later members can complete that target and change where it points.
    # After the loop every member is materialized, so re-resolve each link and refuse
    # the release if any of them lands outside the extraction root.
    for parent, directories, files in os.walk(str(destination), followlinks=False):
        for name in list(directories) + list(files):
            entry = Path(parent)/name
            if not entry.is_symlink():
                continue
            try:
                contained = inside(entry)
            except (OSError, RuntimeError):
                contained = False
            if not contained:
                raise ValueError('Extracted symlink escapes extraction root: ' + str(entry))


# ---- what a bundled binary needs to start ------------------------------------------------
#
# The pinned bd 1.2.2 was built against glibc 2.34 and cannot start on RHEL 8 (glibc 2.28);
# nothing noticed, because every installation ran on a newer host (kittrial-5bb.161). So a
# release is checked twice: when it is built, against the glibc of the target it is built
# for, and when it is installed, by starting every bundled binary on the target itself.
# What a binary needs is read from the file, so the refusal can name it; no objdump or ldd
# is needed on the host. Like the rest of this file, Python 3.6 standard library only.

PT_LOAD, PT_DYNAMIC, PT_INTERP = 1, 2, 3
DT_STRTAB, DT_VERNEED, DT_VERNEEDNUM = 5, 0x6ffffffe, 0x6fffffff
GLIBC = re.compile(r'^GLIBC_(\d+(?:\.\d+)+)$')
VERSION = re.compile(r'^\d+(?:\.\d+)+$')
#: The vendored binaries, with the arguments that make each say its version and stop.
BINARIES = (('bd', ['--version']), ('dolt', ['version']))
UNREADABLE = 'Not a readable ELF file'


def version_tuple(text):
    return tuple(int(part) for part in text.split('.'))


def elf_needs(data):
    """What an ELF executable needs in order to start, or None when ``data`` is not ELF.

    ``static``: no program interpreter is named, so no shared library is loaded.
    ``interpreter``: the loader a dynamic executable asks for. ``versions``: the symbol
    versions it requires of each shared library (``.gnu.version_r``, found through the
    dynamic segment, so a file without section headers is read too). ``glibc``: the
    highest ``GLIBC_x.y`` among them: the oldest glibc the file can start on.
    """
    if data[:4] != b'\x7fELF':
        return None
    try:
        if data[4] not in (1, 2) or data[5] not in (1, 2):
            raise ValueError(UNREADABLE)
        wide, order = data[4] == 2, '<' if data[5] == 1 else '>'
        if wide:
            phoff, = struct.unpack_from(order + 'Q', data, 32)
            phentsize, phnum = struct.unpack_from(order + 'HH', data, 54)
        else:
            phoff, = struct.unpack_from(order + 'I', data, 28)
            phentsize, phnum = struct.unpack_from(order + 'HH', data, 42)
        loads, interpreter, dynamic = [], None, None
        for index in range(phnum):
            at = phoff + index * phentsize
            if wide:
                kind, _, offset, address, _, size = struct.unpack_from(order + 'IIQQQQ', data, at)
            else:
                kind, offset, address, _, size = struct.unpack_from(order + 'IIIII', data, at)
            if kind == PT_LOAD:
                loads.append((address, offset, size))
            elif kind == PT_INTERP:
                interpreter = data[offset:offset + size].split(b'\0')[0].decode('ascii', 'replace')
            elif kind == PT_DYNAMIC:
                dynamic = (offset, size)

        def located(address):
            for start, offset, size in loads:
                if start <= address < start + size:
                    return offset + address - start
            raise ValueError(UNREADABLE)

        def text(at):
            end = data.index(b'\0', at)
            return data[at:end].decode('ascii', 'replace')
        tags = {}
        if dynamic is not None:
            entry, form = (16, 'qQ') if wide else (8, 'iI')
            for at in range(dynamic[0], dynamic[0] + dynamic[1] - entry + 1, entry):
                tag, value = struct.unpack_from(order + form, data, at)
                if tag == 0:
                    break
                tags.setdefault(tag, value)
        versions = {}
        if DT_VERNEED in tags and DT_STRTAB in tags:
            strings, at = located(tags[DT_STRTAB]), located(tags[DT_VERNEED])
            for _ in range(min(tags.get(DT_VERNEEDNUM, 0), 4096)):
                _, count, name, aux, following = struct.unpack_from(order + 'HHIII', data, at)
                wanted, entry = versions.setdefault(text(strings + name), []), at + aux
                for _ in range(min(count, 4096)):
                    _, _, _, symbol, onward = struct.unpack_from(order + 'IHHII', data, entry)
                    wanted.append(text(strings + symbol))
                    if not onward:
                        break
                    entry += onward
                if not following:
                    break
                at += following
    except (struct.error, IndexError, ValueError):
        raise ValueError(UNREADABLE)
    found = [GLIBC.match(symbol).group(1) for names in versions.values() for symbol in names if GLIBC.match(symbol)]
    return {'static': interpreter is None, 'interpreter': interpreter,
            'versions': {name: sorted(set(names)) for name, names in versions.items()},
            'glibc': max(found, key=version_tuple) if found else None}


def describe_needs(needs):
    """One clause for a refusal or a note: what the file itself says it needs."""
    if needs is None:
        return 'it is not an ELF executable'
    if needs['static']:
        return 'it is statically linked and needs no glibc'
    if needs['glibc']:
        return 'it needs glibc %s or later' % needs['glibc']
    return 'it is dynamically linked and names no glibc version'


def host_glibc():
    """This host's glibc version (``2.28``), or None where the C library does not say."""
    try:
        found = os.confstr('CS_GNU_LIBC_VERSION')
    except (AttributeError, ValueError, OSError):
        return None
    match = re.match(r'^glibc (\d+(?:\.\d+)+)$', found or '')
    return match.group(1) if match else None


def archive_member(data, name):
    """The bytes of the regular file ``name`` in a tar archive, following links inside the archive."""
    wanted = str(_safe_path(name)).replace(os.sep, '/')
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:*') as archive:
        members = {}
        for item in archive:
            try:
                members[str(_safe_path(item.name)).replace(os.sep, '/')] = item
            except ValueError:
                continue
        for _ in range(8):
            item = members.get(wanted)
            if item is None:
                break
            if item.isfile():
                return archive.extractfile(item).read()
            if item.issym():
                wanted = str(_safe_path(os.path.dirname(wanted) + '/' + item.linkname
                                        if os.path.dirname(wanted) else item.linkname)).replace(os.sep, '/')
            elif item.islnk():
                wanted = str(_safe_path(item.linkname)).replace(os.sep, '/')
            else:
                break
    raise ValueError('Archive has no file ' + name)


def pin_of(lock, name, data):
    """Which pinned entry of versions.json the archive ``data`` is: ``name`` or ``name_static``.

    A binary may be pinned twice (kittrial-5bb.161): ``bd`` is upstream's release, which needs
    glibc 2.34; ``bd_static`` is the same version built without cgo, for hosts with an older
    glibc. A release bundles whichever archive it was given, and it must be one of the two.
    """
    for key in (name, name + '_static'):
        if isinstance(lock.get(key), dict) and lock[key].get('sha256') == digest(data):
            return key
    raise ValueError(name + ' archive differs from versions.json pin')


def vendored(lock, name, data):
    """The binary ``name`` out of its pinned archive (``member`` in versions.json, else the name itself)."""
    pin = pin_of(lock, name, data)
    wanted = lock[pin].get('member', name)
    if not wanted or not isinstance(wanted, str):
        raise ValueError('versions.json is damaged: the member of %s must be a name that is not empty' % pin)
    return archive_member(data, wanted)


#: How a scratch directory is removed when a bundled binary leaves a detached child behind.
#: bd --version forks a child that writes the usage-metrics event kit just after bd exits, and
#: dolt version re-executes itself as dolt send-metrics (kittrial-5bb.166), so the directory can
#: fill again between the listing and the rmdir.
#: Removal is retried, and each check happens a whole pause after the removal it judges:
#: a writer that recreates the directory a moment later must not leave it in TMPDIR.
SCRATCH_TRIES, SCRATCH_PAUSE, SCRATCH_QUIET = 200, 0.1, 2


def remove_scratch(scratch):
    """Remove a scratch directory, tolerating a binary's detached child still writing into it.

    ``build``'s run check put HOME in a temporary directory and removed it at once, so about one
    build in three died with ``[Errno 39] Directory not empty`` and the folder stayed in TMPDIR.
    What refilled it outlives the command that was started: bd 1.2.2 writes
    ``HOME/.config/bd/config.yaml`` and queues its usage-metrics event kit in
    ``HOME/.beads/eventsData/`` from a detached child, ``dolt version`` re-executes itself as
    a detached ``dolt send-metrics`` and writes its global config, a version-check file and an
    event lock under ``HOME/.dolt/``. ``starts`` passes each program's own switch
    (``BD_DISABLE_METRICS=1``, the same guard the runtime sets in ``admin.environment``, and
    ``DOLT_DISABLE_EVENT_FLUSH=1``), which stops both children; removal is the guard that does
    not depend on either program behaving, so a late writer cannot fail a release check or
    leave its scratch in TMPDIR. Returns whether the directory is gone.
    """
    scratch = Path(scratch)
    quiet = 0
    for attempt in range(SCRATCH_TRIES):
        try:
            shutil.rmtree(str(scratch), ignore_errors=True)
        except OSError:
            pass
        time.sleep(SCRATCH_PAUSE)
        if scratch.exists():                      # a detached writer put it back
            quiet = 0
        else:
            quiet += 1
            if quiet >= SCRATCH_QUIET:            # gone for a whole quiet pause: it stays gone
                return True
    return not scratch.exists()


#: What a trial says about the program itself, as in bootstrap.py (this tool runs alone, so it has its own copy): the
#: limit, the errors and the signals of a program that cannot run here. Anything else says something about the machine.
START_SECONDS = 60
_CANNOT_ERRORS = (errno.ENOEXEC, errno.ENOENT, errno.EACCES, errno.EPERM, errno.ELOOP, errno.ENOTDIR,
                  errno.ENAMETOOLONG, getattr(errno, 'ELIBBAD', errno.ENOEXEC))
_CANNOT_SIGNALS = tuple(getattr(signal, name) for name in ('SIGILL', 'SIGSEGV', 'SIGBUS', 'SIGFPE', 'SIGABRT', 'SIGSYS')
                        if hasattr(signal, name))


class NoAnswer(ValueError):
    """A program did not answer. That says something about the machine, not about the program or its release."""


#: The errors that say the machine lacks something now: space, quota, open files, memory, a process.
_NO_ROOM = (errno.ENOSPC, getattr(errno, 'EDQUOT', errno.ENOSPC), errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EAGAIN)


def _not_tried(why):
    return NoAnswer('it could not be tried, so its programs did not answer (%s): run it again when the machine has room '
                    'for it' % why)


@contextmanager
def _trying():
    """While an installed release is tried: when the machine lacks something, that is no fault of the release."""
    try:
        yield
    except MemoryError:
        raise _not_tried(os.strerror(errno.ENOMEM)) from None
    except OSError as error:
        if error.errno not in _NO_ROOM:
            raise
        raise _not_tried(plain(error)) from None


def _scratch():
    """The scratch folder of a trial."""
    try:
        return Path(tempfile.mkdtemp(prefix='office-release-verify-'))
    except OSError as error:
        raise _not_tried('no scratch folder can be made: %s' % plain(error)) from None


def starts(label, path, arguments, scratch):
    """Start ``path`` with ``arguments``; return what it said, or raise saying why it cannot start here, or that it did
    not answer.

    Both bundled binaries leave a detached child behind unless they are told not to: bd queues its
    usage-metrics event kit, and dolt re-executes itself as ``dolt send-metrics`` after the command
    returns. The guard each one documents is passed here (kittrial-5bb.166): ``BD_DISABLE_METRICS=1``
    for bd and ``DOLT_DISABLE_EVENT_FLUSH=1`` for dolt. Both were measured, not assumed; dolt's
    ``metrics.disabled`` global setting does NOT stop the child.
    """
    path = os.path.abspath(str(path))             # it is started from the scratch directory
    try:
        done = subprocess.run([path] + list(arguments), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=START_SECONDS, cwd=str(scratch),
                              env=dict(os.environ, HOME=str(scratch), BD_DISABLE_METRICS='1',
                                       DOLT_DISABLE_EVENT_FLUSH='1'))
        code, said = done.returncode, done.stdout.decode('utf-8', 'replace')
        slow = 'signal %d ended it before it answered' % -code if code < 0 and -code not in _CANNOT_SIGNALS else None
    except subprocess.TimeoutExpired:
        slow = 'no answer within %d seconds' % START_SECONDS
    except OSError as error:
        code, said = None, error.strerror or str(error)
        slow = None if error.errno in _CANNOT_ERRORS else 'it could not be started: %s' % ' '.join(said.split())
    if slow:
        raise NoAnswer('%s did not answer (%s): run it again when the machine is less busy' % (label, slow))
    if code == 0:
        return said.strip()
    lines = [line.strip() for line in said.split('\n') if line.strip()]
    # The loader's own sentence, when there is one: "version `GLIBC_2.34' not found (required by ...)".
    reason = next((line for line in lines if 'not found' in line or 'No such file' in line), lines[-1] if lines else 'it said nothing')
    try:
        needs = describe_needs(elf_needs(Path(path).read_bytes()))
    except (OSError, ValueError):
        needs = 'it could not be read as an ELF file'
    here = host_glibc()
    raise ValueError('%s cannot start on this host%s: %s. The file says %s; this host has %s. '
                     'A release must carry a build of it for this host (docs/OFFICE_SERVICE.md)'
                     % (label, '' if code is None else ' (exit code %d)' % code, reason[:300], needs,
                        'glibc ' + here if here else 'a C library that does not state a glibc version'))


def start_vendored(kit, scratch):
    """Start bd and dolt out of an unpacked kit's vendored archives. Returns what each said."""
    kit, scratch = Path(kit), Path(scratch)
    try:
        lock = json.loads((kit/'versions.json').read_text(encoding='utf-8'))
        archives = {name: (kit/'vendor'/(name + '.tar.gz')).read_bytes() for name, _ in BINARIES}
        if not isinstance(lock, dict):
            raise ValueError('not an object')
    except (OSError, ValueError) as error:
        if getattr(error, 'errno', None) in _NO_ROOM:
            raise
        raise ValueError('Release lacks versions.json or a vendored bd or dolt archive') from None
    said = {}
    try:
        for name, arguments in BINARIES:
            target = scratch/name
            try:
                program = vendored(lock, name, archives[name])
            except DAMAGED as error:
                raise ValueError('its bundled %s archive cannot be read: it is cut short or damaged (%s)'
                                 % (name, plain(error))) from None
            try:
                scratch.mkdir(parents=True, exist_ok=True)
                target.write_bytes(program)
                target.chmod(0o755)
            except OSError as error:                       # about the scratch folder, not about the release
                raise _not_tried('the scratch folder cannot be written: %s' % plain(error)) from None
            pin = pin_of(lock, name, archives[name])
            said[name] = '%s%s' % ('' if pin == name else '(%s) ' % pin,
                                   starts(name, target, arguments, scratch))
    finally:
        remove_scratch(scratch)
    return said


def _git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def _generate_interfaces(args, repo, commit, sources):
    """interfaces.json for this release, generated from the saved register snapshot (kittrial-5bb.618, C4), and the
    snapshot's sha. Build host only: the installer never imports interfaces_build."""
    import interfaces_build
    if 'interfaces.declared.json' not in sources:
        raise ValueError('The source has no interfaces.declared.json: a release declares its interfaces '
                         '(INTERFACE_DISCIPLINE section 2)')
    snapshot = Path(args.register_snapshot).read_bytes()
    previous = Path(args.previous_interfaces).read_bytes() if args.previous_interfaces else None

    def pinned(pin_commit, path):
        done = subprocess.run(['git', '-C', str(repo), 'show', '%s:%s' % (pin_commit, path)],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return done.stdout if done.returncode == 0 else None
    raw, _ = interfaces_build.generate(sources['interfaces.declared.json'], snapshot, commit, shipped=sources.get,
                                       pinned=pinned, previous_raw=previous, no_previous=args.no_previous_candidate)
    return raw, digest(snapshot)


def build(args):
    repo = Path(args.repo).resolve()
    commit = _git(repo, 'rev-parse', '--verify', args.commit+'^{commit}').decode().strip()
    if not re.match(r'^[0-9a-f]{40}$', commit):
        raise ValueError('Source commit must resolve to a full SHA-1 commit')
    if not ID.match(args.build_id):
        raise ValueError('Build ID must be a safe release directory name')
    python_archive = Path(args.python_archive).read_bytes()
    if digest(python_archive) != args.python_sha256:
        raise ValueError('Bundled Python archive digest mismatch')
    if _safe_path(args.python_executable) != Path(args.python_executable):
        raise ValueError('Python executable must be a normal relative archive path')
    archived = _git(repo, 'archive', '--format=tar', commit)
    files = {}
    sources = {}        # kittrial-5bb.618: the declaration and every regular file under contracts/
    with tarfile.open(fileobj=io.BytesIO(archived), mode='r:') as source:
        for item in source:
            if item.name in ('VERSION', 'client.py', 'version.py'):
                files[item.name] = source.extractfile(item).read()
            if item.name == 'versions.json':
                lock = json.load(source.extractfile(item))
            if item.isfile() and (item.name == 'interfaces.declared.json' or item.name.startswith('contracts/')):
                sources[item.name] = source.extractfile(item).read()
    if set(files) != {'VERSION', 'client.py', 'version.py'}:
        raise ValueError('Source archive lacks version/provenance inputs')
    if 'lock' not in locals():
        raise ValueError('Source archive lacks versions.json')
    interfaces, snapshot_sha = _generate_interfaces(args, repo, commit, sources)
    vendors = {}
    pins = {}
    for name, path in (('bd', args.bd_archive), ('dolt', args.dolt_archive)):
        if not Path(path).is_file():
            raise ValueError('The --%s-archive file does not exist: %s' % (name, path))
        vendors[name] = Path(path).read_bytes()
        pins[name] = pin_of(lock, name, vendors[name])
        print('office-release: %s archive is the pinned entry %s' % (name, pins[name]), file=sys.stderr)
    # Every bundled binary: what it needs (recorded in the manifest), whether that fits the
    # target's glibc when one is named, and whether bd and dolt start on this build host.
    glibc = args.target_glibc
    if glibc is not None and not VERSION.match(glibc):
        raise ValueError('--target-glibc must be a glibc version such as 2.28')
    payloads = [('python', archive_member(python_archive, args.python_executable))] + \
        [(name, vendored(lock, name, vendors[name])) for name, _ in BINARIES]
    binaries, too_new = {}, []
    for name, payload in payloads:
        needs = elf_needs(payload)
        binaries[name] = None if needs is None else {'static': needs['static'], 'glibc': needs['glibc']}
        print('office-release: %s: %s' % (name, describe_needs(needs)), file=sys.stderr)
        if glibc is not None and needs is not None and needs['glibc'] \
                and version_tuple(needs['glibc']) > version_tuple(glibc):
            too_new.append('%s needs glibc %s' % (name, needs['glibc']))
    if too_new:
        raise ValueError('%s; the target has glibc %s. It could not start there. Bundle a build of it for the '
                         'target: for bd, the archive versions.json pins as bd_static (docs/OFFICE_SERVICE.md)'
                         % ('; '.join(too_new), glibc))
    if not args.no_run_check:
        scratch = Path(tempfile.mkdtemp(prefix='office-release-check-'))
        try:
            for (name, arguments), (_, payload) in zip(BINARIES, payloads[1:]):
                candidate = scratch/name
                candidate.write_bytes(payload)
                candidate.chmod(0o755)
                try:
                    starts(name, candidate, arguments, scratch)
                except ValueError as error:
                    raise ValueError('%s. This was the build host; if it is older than the target and cannot run '
                                     'the target\'s binaries, build with --no-run-check' % error)
        finally:
            if not remove_scratch(scratch):
                print('office-release: could not remove the run-check scratch directory %s' % scratch,
                      file=sys.stderr)
    provenance = {'schema_version': 1, 'component': 'orchestra-kit',
                  'version': files['VERSION'].decode('utf-8').strip(),
                  'source_commit': commit, 'build_id': args.build_id,
                  'files': {name: digest(value.replace(b'\r\n', b'\n'))
                            for name, value in files.items()}}
    source_bytes = io.BytesIO()
    with tarfile.open(fileobj=source_bytes, mode='w') as target:
        with tarfile.open(fileobj=io.BytesIO(archived), mode='r:') as source:
            for item in source:
                if item.name in ('provenance.json', 'interfaces.json'):
                    continue
                target.addfile(item, source.extractfile(item) if item.isfile() else None)
        for name, data in (('provenance.json', canonical(provenance)+b'\n'),
                           ('interfaces.json', interfaces),
                           ('vendor/bd.tar.gz', vendors['bd']),
                           ('vendor/dolt.tar.gz', vendors['dolt'])):
            target.addfile(member(name, data), io.BytesIO(data))
    manifest = {'schema_version': 1, 'build_id': args.build_id, 'source_commit': commit,
                'version': provenance['version'], 'source_sha256': digest(source_bytes.getvalue()),
                'python_sha256': digest(python_archive),
                'python_executable': args.python_executable,
                # Additive: what each bundled binary needs, and the glibc the build was checked against.
                'binaries': binaries, 'target_glibc': glibc, 'pins': pins,
                # Additive (kittrial-5bb.618): the generated interfaces.json and the register snapshot it came from.
                'interfaces_sha256': digest(interfaces), 'register_snapshot_sha256': snapshot_sha}
    output = Path(args.output)
    if output.exists():
        raise ValueError('Refusing to replace existing artifact')
    with tarfile.open(str(output), mode='w:gz') as package:
        for name, data in (('manifest.json', canonical(manifest)+b'\n'),
                           ('source.tar', source_bytes.getvalue()),
                           ('python.tar.gz', python_archive)):
            package.addfile(member(name, data), io.BytesIO(data))
    print('%s  %s' % (digest(output.read_bytes()), output))


def _read_package(path):
    contents = {}
    try:
        with tarfile.open(str(path), mode='r:gz') as package:
            for item in package:
                if item.name not in ('manifest.json', 'source.tar', 'python.tar.gz') or not item.isfile():
                    raise ValueError('Unexpected release package member: ' + item.name)
                if item.name in contents:
                    raise ValueError('Duplicate release package member: ' + item.name)
                contents[item.name] = package.extractfile(item).read()
    except DAMAGED + (OSError,) as error:
        # kittrial-rzpl: an archive cut short (its checksum file made from the short copy) was a traceback.
        raise ValueError('The release archive %s cannot be read: it is cut short or damaged (%s). Copy it again, '
                         'with its .sha256, and install again; nothing was changed' % (path, plain(error))) from None
    if set(contents) != {'manifest.json', 'source.tar', 'python.tar.gz'}:
        raise ValueError('Incomplete release package')
    try:
        manifest = json.loads(contents['manifest.json'].decode('utf-8'))
    except ValueError:
        raise ValueError('Release manifest is not JSON') from None
    # What the rest reads from it is asked for here: a manifest that is not an object, or that
    # lacks one of these, was a traceback further on (kittrial-5bb.190).
    if not isinstance(manifest, dict) or not all(isinstance(manifest.get(field), str) and manifest[field]
                                                 for field in ('build_id', 'python_executable')):
        raise ValueError('Release manifest is not an object that names its build_id and python_executable')
    if (manifest.get('schema_version') != 1 or not ID.match(manifest.get('build_id', '')) or
            digest(contents['source.tar']) != manifest.get('source_sha256') or
            digest(contents['python.tar.gz']) != manifest.get('python_sha256')):
        raise ValueError('Release manifest or inner archive digest mismatch')
    return manifest, contents


def _link(root, name, target):
    temporary = root/('.'+name+'.new')
    if temporary.exists() or temporary.is_symlink():
        temporary.unlink()
    temporary.symlink_to(target)
    os.replace(str(temporary), str(root/name))


def _current(root, name):
    link = root/name
    if not link.is_symlink():
        return None
    target = os.readlink(str(link))
    resolved = (root/target).resolve()
    if not str(resolved).startswith(str((root/'releases').resolve())+os.sep):
        raise ValueError(name + ' points outside releases')
    return target


RESTART = 'Restart the supervised service after this release switch; running processes must not mix revisions.'

#: kittrial-rzpl: one install, activate or rollback at a time in an install root. The second does not
#: wait: it says that another one is running and changes nothing.
LOCK_NAME = '.office-release.lock'


class Busy(ValueError):
    """Another install, activate or rollback holds the install root's lock."""


@contextmanager
def release_lock(root):
    import fcntl
    path = root/LOCK_NAME
    refused = '%s is %s: refused, and nothing was changed. Remove it by hand and run this again'
    try:
        # A link in its place is never followed; O_NONBLOCK: nor is a FIFO waited for.
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(refused % (path, 'a symbolic link')) from None
        if error.errno in (errno.EISDIR, errno.ENXIO):
            raise ValueError(refused % (path, 'not a regular file')) from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(refused % (path, 'not a regular file'))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy('Another install, activate or rollback is running in %s (it holds %s): nothing was changed. '
                       'Run this again when it has ended' % (root, path)) from None
        yield
    finally:
        os.close(fd)


def _existing_root(raw):
    """The install root of activate, rollback and verify: it must exist; one sentence when it does not."""
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        raise ValueError('The install root %s does not exist (or is not a folder): name the folder the release was '
                         'installed in' % root)
    return root


def _writable(root):
    """One sentence when this account cannot write in ``root``."""
    if not os.access(str(root), os.W_OK | os.X_OK):
        raise ValueError('This account may not write in %s: nothing was changed. Use a folder this account can '
                         'write, or the account that owns it' % root)


def _needs_manifest():
    """The interface check needs tools/interfaces_manifest.py beside this tool (kittrial-5bb.618)."""
    if interfaces_manifest is None:
        raise ValueError('interfaces_manifest.py is not beside this tool: publish it with office_release.py '
                         '(the interface check needs it)')


class InterfacesRefused(Exception):
    """The interface check refused (exit 2): the lines were printed; nothing was switched."""


def _records(args, root):
    """The box's installed-interfaces/ folder (kittrial-5bb.618, the PM's Q2): --installed-interfaces, else beside the
    install root."""
    chosen = getattr(args, 'installed_interfaces', None)
    return (Path(chosen).expanduser().resolve() if chosen else root.parent/'installed-interfaces')


def _release_interfaces(release):
    """(raw, document) of a release folder's kit/interfaces.json, or (None, None) for a release built before it."""
    path = release/'kit'/'interfaces.json'
    if not path.is_file():
        return None, None
    raw = path.read_bytes()
    return raw, interfaces_manifest.parse(raw)


def _component_of(release):
    """The component named by a release's interfaces.json, or None (none, unreadable, or no companion module): it only
    decides which record a release that carries none removes."""
    if release is None or interfaces_manifest is None:
        return None
    try:
        document = _release_interfaces(release)[1]
    except (OSError, ValueError):
        return None
    return document['component'] if document else None


def _check_interfaces(release, records, first_release=False, warn_only=False):
    """Run the interface check of ``release`` against the box; print its lines; raise InterfacesRefused on a refusal
    unless ``warn_only`` (rollback: the way back stays open, C1). Returns (raw, document, findings)."""
    _needs_manifest()
    raw, document = _release_interfaces(release)
    if document is None:
        print('This release has no interfaces.json: the interface check was not run.')
        return None, None, []
    findings = interfaces_manifest.check(document, interfaces_manifest.load_installed(str(records)), first_release)
    if warn_only:
        # The way back is never refused (C1): what would refuse going forward is said as a warning.
        findings = [(interfaces_manifest.WARN, 'WARNING' + line[len('REFUSED'):]) if level == interfaces_manifest.REFUSE
                    else (level, line) for level, line in findings]
    for _, line in findings:
        print('\n'.join(interfaces_manifest.phone(line)))      # C5: at most 72 characters a line
    refused = [line for level, line in findings if level == interfaces_manifest.REFUSE]
    if refused and not warn_only:
        print('Interfaces: REFUSED (%d). Nothing was switched.' % len(refused))
        raise InterfacesRefused()
    return raw, document, findings


def _record(records, raw, left, action, build_id, first_release, findings):
    """After a successful switch: the box's record is the now-current release's interfaces.json (C3), or none when
    it carries none; the event goes to the log."""
    if raw is not None:
        component = interfaces_manifest.write_record(str(records), raw)
    else:
        component = left
        if left:
            interfaces_manifest.remove_record(str(records), left)
    interfaces_manifest.log_event(str(records), {
        'action': action, 'release': build_id, 'component': component, 'first_release': bool(first_release),
        'findings': [line for _, line in findings]})
    if first_release:
        print('Record --first-release in the install checkpoint (logged in %s).' % (records/interfaces_manifest.LOG_NAME))


def _installed_manifest(release):
    """The manifest stored in an installed release, as far as this tool reads it.

    A release folder is the operator's to look into, and its manifest was read as whatever the
    JSON happened to be: `[]` in it, or an object without its interpreter, answered a Python
    traceback from `activate` and `verify` (kittrial-5bb.190). Raises ValueError with a sentence.
    """
    path = release/'manifest.json'
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError('the release has no manifest: %s is missing, so it is incomplete' % path) from None
    except OSError as error:
        if error.errno in _NO_ROOM:
            raise
        raise ValueError('its manifest cannot be read (%s)' % plain(error)) from None
    except (ValueError, RecursionError):
        raise ValueError('%s is not JSON: the release cannot be read' % path) from None
    if not isinstance(manifest, dict):
        raise ValueError('%s is not a JSON object: the release cannot be read' % path)
    for field in ('build_id', 'python_executable'):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise ValueError('%s does not name its %s: the release cannot be read' % (path, field))
    return manifest


def _switch(root, old, target):
    """The two links of a switch: `previous` first, then `current`.

    They are two renames and a run can be killed between them. In this order nothing that is
    served has changed by then (`current` still names the old release, which is whole) and the
    same command again completes the switch; `previous` names the old release too, which
    `rollback` refuses with a sentence. The other order would leave `current` on the new release
    and `previous` on whatever it named before: `rollback` would then go, without a word, to a
    release that was never the one before this (kittrial-5bb.190).
    """
    if old:
        _link(root, 'previous', old)
    _link(root, 'current', target)


def _starts_as_installed(release, manifest):
    """Start an INSTALLED release's interpreter and its bundled bd and dolt, as `install` starts a new
    one before it switches to it. Raises ValueError with the reason when one does not start."""
    executable = release/'python-runtime'/_safe_path(manifest['python_executable'])
    if not executable.is_file():
        raise ValueError('Bundled Python executable missing')
    # Everything is started from a scratch directory of its own (it is HOME and the working
    # directory of what is started): nothing is written into the installed release.
    scratch = _scratch()
    try:
        result = starts('The bundled Python', executable, ['--version'], scratch)
        if not re.search(r'Python 3\.(1[0-9]|[2-9][0-9])\.', result):
            raise ValueError('Bundled interpreter must be Python 3.10 or newer')
        start_vendored(release/'kit', scratch/'start-check')
    finally:
        remove_scratch(scratch)


def _switch_to_installed(root, build_id, manifest, compared, records=None, first_release=False):
    """Make an already installed release the current one (kittrial-5bb.189).

    After `rollback` the release that was rolled back FROM is still installed, and `install` of
    its archive answered "Release ID already installed": an operator who had gone back could not
    go forward again without building the same thing under a new id. ``compared`` says what the
    release was compared with, for the line that is printed.
    """
    target = 'releases/'+build_id
    old = _current(root, 'current')
    if old == target:
        print('Release %s is already installed and is the current one; nothing was changed.' % build_id)
        return
    # kittrial-5bb.618 (C1): going forward to an installed release runs the interface check first.
    records = records if records is not None else root.parent/'installed-interfaces'
    raw, _, findings = _check_interfaces(root/target, records, first_release)
    interfaces_manifest.preflight(str(records))
    _starts_as_installed(root/target, manifest)
    left = _component_of(root/old if old else None)
    _switch(root, old, target)
    _record(records, raw, left, 'activate', build_id, first_release, findings)
    print('Current release is now %s (it was installed already; %s) source=%s previous=%s'
          % (build_id, compared, manifest.get('source_commit'), old or 'none'))
    print(RESTART)


def install(args):
    archive = Path(args.archive)
    try:
        data = archive.read_bytes()
    except OSError as error:
        raise ValueError('The release archive %s cannot be read (%s): nothing was changed'
                         % (archive, error.strerror or error)) from None
    if digest(data) != args.sha256:
        raise ValueError('Release artifact SHA-256 mismatch')
    manifest, contents = _read_package(archive)
    root = Path(args.install_root).expanduser().resolve()
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    _writable(probe if not root.exists() else root)
    root.mkdir(parents=True, exist_ok=True)
    _writable(root)
    with release_lock(root):
        _install(args, root, manifest, contents)


def _install(args, root, manifest, contents):
    releases = root/'releases'
    releases.mkdir(exist_ok=True)
    final = releases/manifest['build_id']
    if final.exists():
        # The same release again (the way forward after a rollback): switched to, not unpacked a
        # second time, and only when it IS the same: the installed manifest is this archive's,
        # byte for byte, so the build id, the source and the interpreter digests are these.
        installed = final/'manifest.json'
        if final.is_symlink() or not final.is_dir() or not installed.is_file() \
                or installed.read_bytes() != contents['manifest.json']:
            raise ValueError('Release ID already installed, and what is installed under it is not this archive '
                             '(the manifests differ, or the installed release is incomplete). A different build '
                             'needs a build id of its own')
        _switch_to_installed(root, manifest['build_id'], manifest, 'its manifest is this archive\'s',
                             _records(args, root), args.first_release)
        return
    records = _records(args, root)
    staged = Path(tempfile.mkdtemp(prefix='.office-release-', dir=str(releases)))
    try:
        safe_extract(contents['source.tar'], staged/'kit')
        safe_extract(contents['python.tar.gz'], staged/'python-runtime')
        executable = staged/'python-runtime'/_safe_path(manifest['python_executable'])
        if not executable.is_file():
            raise ValueError('Bundled Python executable missing')
        result = starts('The bundled Python', executable, ['--version'], staged)
        if not re.search(r'Python 3\.(1[0-9]|[2-9][0-9])\.', result):
            raise ValueError('Bundled interpreter must be Python 3.10 or newer')
        # bd and dolt must start on THIS host before anything is switched (kittrial-5bb.161).
        start_vendored(staged/'kit', staged/'.start-check')
        # kittrial-5bb.618: the interface check, and a writable record folder, before anything is switched (C3).
        raw, _, findings = _check_interfaces(staged, records, args.first_release)
        interfaces_manifest.preflight(str(records))
        (staged/'manifest.json').write_bytes(contents['manifest.json'])
        os.rename(str(staged), str(final))
    except BaseException:
        shutil.rmtree(str(staged), ignore_errors=True)
        raise
    old = _current(root, 'current')
    left = _component_of(root/old if old else None)
    _switch(root, old, 'releases/'+manifest['build_id'])
    _record(records, raw, left, 'install', manifest['build_id'], args.first_release, findings)
    print('Installed %s source=%s previous=%s' % (manifest['build_id'],
                                                  manifest.get('source_commit'), old or 'none'))
    print(RESTART)


def activate(args):
    """Switch to a release that is installed, by its build id, when there is no archive at hand."""
    root = _existing_root(args.install_root)
    if not ID.match(args.release or ''):
        raise ValueError('Not a release id: name the folder under releases/')
    _writable(root)
    with release_lock(root):
        _activate(args, root)


def _activate(args, root):
    final = root/'releases'/args.release
    if final.is_symlink() or not final.is_dir() or not (final/'manifest.json').is_file():
        raise ValueError('No installed release %s under %s' % (args.release, root/'releases'))
    manifest = _installed_manifest(final)
    if manifest.get('build_id') != args.release:
        raise ValueError('The release installed under %s says it is %s' % (args.release, manifest.get('build_id')))
    _switch_to_installed(root, args.release, manifest,
                         'not compared with an archive: `install` of its archive does that',
                         _records(args, root), args.first_release)


def _installed_names(root):
    return sorted(entry.name for entry in (root/'releases').iterdir()
                  if entry.is_dir() and not entry.is_symlink() and ID.match(entry.name)) \
        if (root/'releases').is_dir() else []


def _loads_the_service(release, manifest):
    """The release's own Python imports the service modules from the release's own kit, or a ValueError says why not:
    NoAnswer when it did not answer.

    -E -s -B: no PYTHONPATH or other PYTHON* setting and no user site-packages, so a module that the release lacks is
    not taken from somewhere else; and no byte code is written into the installed release."""
    python = release/'python-runtime'/_safe_path(manifest['python_executable'])
    scratch, slow = _scratch(), None
    try:
        done = subprocess.run([str(python), '-E', '-s', '-B', '-c', 'import admin, office_service, http_service'],
                              cwd=str(release/'kit'), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=120, env=dict(os.environ, HOME=str(scratch)))
        said = [line.strip() for line in done.stdout.decode('utf-8', 'replace').split('\n') if line.strip()]
        code = done.returncode
        if code < 0 and -code not in _CANNOT_SIGNALS:
            slow = 'signal %d ended it before it answered' % -code
    except subprocess.TimeoutExpired:
        slow = 'no answer within 120 seconds'
    except OSError as error:
        code, said = None, [plain(error)]
        if error.errno not in _CANNOT_ERRORS:
            slow = 'it could not be started: %s' % said[0]
    finally:
        remove_scratch(scratch)
    if slow:
        raise NoAnswer('its own Python did not answer (%s): run it again when the machine is less busy' % slow)
    if code != 0:
        raise ValueError('its own Python cannot load the service (%s)' % ((said[-1] if said else 'it said nothing')[:300]))


def _usable_to_go_back(root, prior):
    """kittrial-rzpl: before rollback links anything, the release gone back to is checked as activate checks
    one (its manifest, its interpreter, bd and dolt start here) and as verify starts it (its own Python imports the
    service modules). Raises ValueError with what is wrong."""
    release = root/prior
    build_id = prior.rpartition('/')[2]
    manifest = _installed_manifest(release)
    if manifest.get('build_id') != build_id:
        raise ValueError('the release installed under %s says it is %s' % (build_id, manifest.get('build_id')))
    _starts_as_installed(release, manifest)
    _loads_the_service(release, manifest)
    return manifest


def rollback(args):
    with ExitStack() as held:
        try:
            with _trying():                                # it ends before the first link: nothing was changed so far
                root = _existing_root(args.install_root)
                _writable(root)
                held.enter_context(release_lock(root))
                checked = _checked_to_go_back(args, root)
        except NoAnswer as error:
            raise NoAnswer('Nothing was changed: %s' % plain(error)) from None
        _go_back(root, *checked)


def _checked_to_go_back(args, root):
    """All that rollback looks at before its first link, for _go_back."""
    prior = _current(root, 'previous')
    current = _current(root, 'current')
    if not prior or not (root/prior).is_dir():
        raise ValueError('No installed previous release')
    if current and (root/prior).resolve() == (root/current).resolve():
        # What a switch (or a rollback) leaves when it is killed between its two links. Going
        # "back" to the current release printed "Current release is now ..." and changed nothing.
        installed = sorted(entry.name for entry in (root/'releases').iterdir()
                           if entry.is_dir() and not entry.is_symlink() and ID.match(entry.name))
        raise ValueError('previous and current both name %s: a switch was interrupted between its two links, so '
                         'the release to go back to is not recorded. Nothing was changed. Installed: %s. Make the '
                         'one you want the current release with `activate --release ID`, or install its archive '
                         'again' % (current, ', '.join(installed)))
    records = _records(args, root)
    left = _component_of(root/current if current else None)
    # kittrial-rzpl: the release gone back to is checked BEFORE the first link. When it is damaged or cannot
    # start here, neither link changes.
    try:
        with _trying():
            _usable_to_go_back(root, prior)
    except NoAnswer:
        raise
    except (OSError, ValueError) + DAMAGED as error:
        raise ValueError('Nothing was changed: the release to go back to, %s, cannot be used: %s. `activate --release '
                         'ID` picks another one (installed: %s)'
                         % (prior.rpartition('/')[2], plain(error).rstrip('.'), ', '.join(_installed_names(root)))) from None
    # (C1, C3): the interface check only warns, and the warnings come before the switch.
    record = None
    try:
        raw, _, findings = _check_interfaces(root/prior, records, warn_only=True)
        record = (records, raw, left, 'rollback', prior.rpartition('/')[2], False, findings)
    except (OSError, ValueError) as error:          # ManifestError is a ValueError; so is a missing companion
        print('WARNING: the installed-interfaces record was not updated: %s' % plain(error))
    return prior, current, record


def _go_back(root, prior, current, record):
    """The links and the record of a rollback, after _checked_to_go_back."""
    # kittrial-5bb.618 r3 (GLM N-4, C3): `current` first, then the record, then `previous`. Interrupted after the
    # first link, the record is written next; interrupted at `previous`, the record already names what `current`
    # names (and previous == current, which this command refuses with its sentence until activate repairs it).
    _link(root, 'current', prior)
    print('Current release is now ' + prior)
    if record:
        try:
            _record(*record)
        except (OSError, ValueError) as error:
            print('WARNING: the installed-interfaces record was not updated: %s' % plain(error))
    if current:
        _link(root, 'previous', current)
    print('Restart the supervised service after rollback; running processes must not mix revisions.')
    if current:
        # The release that was left is still installed (kittrial-5bb.189).
        print('To go forward again to %s: install its archive again, or `activate --release %s`.'
              % (current, current.rpartition('/')[2]))


def verify(args):
    with _trying():
        root = _existing_root(args.install_root)
        current = _current(root, 'current')
        if not current:
            raise ValueError('No current release')
        release = root/current
        manifest = _installed_manifest(release)
        python = release/'python-runtime'/_safe_path(manifest['python_executable'])
        try:
            _loads_the_service(release, manifest)
        except NoAnswer as error:
            raise NoAnswer('The current release, %s: %s' % (manifest['build_id'], error)) from None
        except ValueError as error:
            raise ValueError('The current release, %s, cannot be used: %s' % (manifest['build_id'], error)) from None
        scratch = _scratch()
        try:
            said = start_vendored(release/'kit', scratch/'start-check')
        finally:
            remove_scratch(scratch)
    print('release=%s source=%s python=%s' % (manifest['build_id'],
                                             manifest.get('source_commit'), python))
    for name, _ in BINARIES:
        print('%s starts on this host: %s' % (name, (said[name].split('\n') or [''])[0][:120]))


def check_interfaces(args):
    """kittrial-5bb.618 (Q3): the install check alone, for any component's release. Never runs vectors; writes
    nothing. Exit 0 (passes, perhaps with warnings) or 2 (refused)."""
    _needs_manifest()
    document = interfaces_manifest.parse(Path(args.release).read_bytes())
    findings = interfaces_manifest.check(document, interfaces_manifest.load_installed(args.installed),
                                         args.first_release)
    for _, line in findings:
        print('\n'.join(interfaces_manifest.phone(line)))      # C5: at most 72 characters a line
    refused = [line for level, line in findings if level == interfaces_manifest.REFUSE]
    print('Interfaces: REFUSED (%d).' % len(refused) if refused else
          'Interfaces: passes%s.' % (' with %d warning(s)' % len(findings) if findings else ''))
    if refused:
        raise InterfacesRefused()


def register_installed(args):
    """kittrial-5bb.618 (Q2): once, for a box that holds a component installed without a record (e.g. refdata RC 7)."""
    _needs_manifest()
    raw = Path(args.interfaces).read_bytes()
    document = interfaces_manifest.parse(raw)
    if (Path(args.installed)/(document['component'] + '.json')).exists():
        raise ValueError('%s already has a record; its installer keeps it' % document['component'])
    interfaces_manifest.write_record(args.installed, raw)
    interfaces_manifest.log_event(args.installed, {'action': 'register-installed', 'component': document['component'],
                                                   'release': document['release']})
    print('Recorded %s (release %s) in %s. Note it in the install checkpoint.'
          % (document['component'], document['release'][:12], args.installed))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action')
    a = sub.add_parser('build')
    a.add_argument('--repo', required=True)
    a.add_argument('--commit', required=True)
    a.add_argument('--build-id', required=True)
    a.add_argument('--python-archive', required=True)
    a.add_argument('--python-sha256', required=True)
    a.add_argument('--python-executable', required=True)
    a.add_argument('--bd-archive', required=True)
    a.add_argument('--dolt-archive', required=True)
    a.add_argument('--output', required=True)
    a.add_argument('--target-glibc', help='the glibc version of the host the release is for (for example 2.28 '
                                          'for RHEL 8); the build refuses a bundled binary that needs a newer one')
    a.add_argument('--no-run-check', action='store_true',
                   help='do not start bd and dolt on the build host (only for a build host that cannot run them)')
    a.add_argument('--register-snapshot', required=True,
                   help='a saved register snapshot: {"schema_version": 1, "items": [interface get KEY --json, ...]}')
    previous = a.add_mutually_exclusive_group(required=True)
    previous.add_argument('--previous-interfaces', help="the previous candidate's interfaces.json (provides never "
                                                         "regress unless retired)")
    previous.add_argument('--no-previous-candidate', action='store_true', help='this is the first candidate')
    records_help = "the box's installed-interfaces/ folder (default: beside the install root)"
    first_help = ('release one only: a consumed interface no installed file names is a warning, not a refusal '
                  '(record it in the install checkpoint)')
    a = sub.add_parser('install')
    a.add_argument('--archive', required=True)
    a.add_argument('--sha256', required=True)
    a.add_argument('--install-root', required=True)
    a.add_argument('--installed-interfaces', help=records_help)
    a.add_argument('--first-release', action='store_true', help=first_help)
    a = sub.add_parser('rollback')
    a.add_argument('--install-root', required=True)
    a.add_argument('--installed-interfaces', help=records_help)
    sub.add_parser('verify').add_argument('--install-root', required=True)
    a = sub.add_parser('activate', help='switch to a release that is already installed (after a rollback, forward again)')
    a.add_argument('--install-root', required=True)
    a.add_argument('--release', required=True, help='its build id: the folder name under releases/')
    a.add_argument('--installed-interfaces', help=records_help)
    a.add_argument('--first-release', action='store_true', help=first_help)
    a = sub.add_parser('check-interfaces', help="check any component's interfaces.json against the box; never runs "
                                                "vectors and writes nothing")
    a.add_argument('--release', required=True, help="the release's interfaces.json")
    a.add_argument('--installed', required=True, help=records_help)
    a.add_argument('--first-release', action='store_true', help=first_help)
    a = sub.add_parser('register-installed', help='once, for a component installed without a record')
    a.add_argument('--interfaces', required=True, help="the installed release's interfaces.json")
    a.add_argument('--installed', required=True, help=records_help)
    args = parser.parse_args(argv)
    if not args.action:
        parser.error('Choose build, install, activate, rollback, verify, check-interfaces or register-installed')
    try:
        globals()[args.action.replace('-', '_')](args)
    except InterfacesRefused:
        return 2
    except OSError as error:
        # kittrial-rzpl: one sentence, not a bare error number.
        print('office-release: %s' % plain(error), file=sys.stderr)
        return 1
    except (ValueError, subprocess.CalledProcessError) + DAMAGED as error:
        print('office-release: %s' % plain(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
