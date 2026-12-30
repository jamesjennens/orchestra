#!/usr/bin/env python3
"""Install only the two digest-pinned binaries into an explicit deployment root."""
import argparse
import errno
import hashlib
import http.client
import io
import json
import os
import platform
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
import zlib
from collections import namedtuple
from contextlib import contextmanager
from pathlib import Path


def _plain(error):
    """What went wrong in words, on one line: the system's text for an error number, never the number."""
    inner = getattr(error, 'reason', None)                     # urllib keeps the system's error in it
    if isinstance(inner, OSError):
        error = inner
    said = error.strerror if isinstance(error, OSError) and error.strerror else error
    return ' '.join(str(said).split()) or type(error).__name__


class RuntimeBusy(SystemExit):
    """Another prepare, or bootstrap.py, works in this runtime folder."""


#: The runtime folders locked by this process, (device, inode) -> the thread: prepare takes the lock and calls
#: install, which asks for it too.
_LOCKED = {}


def _no_link(root):
    """Refuse a runtime folder that is a link: what is changed is always in the folder that was named."""
    if os.path.islink(str(root)):
        raise SystemExit(f'The runtime folder {root} is a symbolic link: refused, and nothing was changed. Name the '
                         'folder itself')


@contextmanager
def runtime_lock(root):
    """One prepare or bootstrap.py at a time in the runtime folder ``root``: an exclusive flock on the folder itself,
    so no file appears in it. It does not wait: the second one raises RuntimeBusy and changes nothing. A link is not
    followed, and the folder at ``root`` must still be the locked one once the lock is held."""
    import fcntl
    _no_link(root)
    fd = os.open(str(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        key = (info.st_dev, info.st_ino)
        if _LOCKED.get(key) == threading.get_ident():
            yield
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeBusy(f'Another prepare is running in the runtime folder {root}: nothing was changed. '
                              'Run this again when it has ended') from None
        except OSError as error:
            raise OSError(error.errno, error.strerror, str(root)) from None
        try:
            now = os.lstat(str(root))
        except FileNotFoundError:
            now = None
        if now is None or (now.st_dev, now.st_ino) != key:
            raise RuntimeBusy(f'The runtime folder {root} was moved or replaced at this moment: nothing was changed. '
                              'Run this again')
        _LOCKED[key] = threading.get_ident()
        try:
            yield
        finally:
            del _LOCKED[key]
    finally:
        os.close(fd)


def _member(name, item, data, source):
    """The binary out of the pinned archive ``data``; one sentence when the archive cannot be read."""
    member = item.get('member', name)                          # without one: the name of the program
    if not member or not isinstance(member, str):
        raise SystemExit(f'{name}: the member of the archive that versions.json names must be a name that is not empty: '
                         'the release is damaged. Install the release again')
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            found = archive.getmember(member)
            if not found.isfile():
                raise SystemExit('Expected a regular binary member')
            return archive.extractfile(found).read()
    except (tarfile.TarError, EOFError, zlib.error, OSError, KeyError) as error:
        raise SystemExit(f'{name}: the archive {source} cannot be read: it is cut short or damaged ({_plain(error)}). '
                         'Install the release again') from None


def _real_bin(root):
    """``root``/bin, which must be a folder and no link when it is there: nothing is changed through a link in its
    place."""
    path = root/'bin'
    refused = f'{path} is %s: refused, and nothing was changed. Remove it by hand and prepare again'
    try:
        found = os.lstat(str(path))
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(found.st_mode):
        raise SystemExit(refused % 'a symbolic link')
    if not stat.S_ISDIR(found.st_mode):
        raise SystemExit(refused % 'not a folder')
    return path


@contextmanager
def _regular(name, path):
    """The regular file ``path``, open for reading, or None when nothing is there. A link (also one that leads
    nowhere) and anything else that is no regular file is refused: it is never followed and gets no receipt."""
    refused = (f'{name}: {path} is %s, not a regular file: refused, and nothing was changed. Remove it by hand and '
               'prepare again')
    try:
        found = os.lstat(str(path))
    except FileNotFoundError:
        yield None
        return
    if stat.S_ISLNK(found.st_mode):
        raise SystemExit(refused % 'a symbolic link')
    if not stat.S_ISREG(found.st_mode):
        raise SystemExit(refused % ('a folder' if stat.S_ISDIR(found.st_mode) else 'a special file'))
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno == errno.ELOOP:                         # it became a link after the look above
            raise SystemExit(refused % 'a symbolic link') from None
        raise
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise SystemExit(refused % 'a special file')
        yield handle


def _runnable(handle):
    """Mode 755 for the open program: through the open file, so never on what a changed name leads to."""
    if stat.S_IMODE(os.fstat(handle.fileno()).st_mode) != 0o755:
        os.fchmod(handle.fileno(), 0o755)


def _no_folder(*paths):
    """Refuse a folder where a temporary file of a prepare belongs, before anything is written there."""
    for path in paths:
        if os.path.isdir(str(path)) and not os.path.islink(str(path)):
            raise SystemExit(f'{path} is a folder, and a temporary file of prepare belongs there: refused. Remove it by '
                             'hand and prepare again')


def _write_new(path, data, mode=None):
    """``data`` in a new file ``path``. What a killed run left under this name goes first; a link is not followed. A
    file that could not be written whole does not stay."""
    _no_folder(path)
    if os.path.lexists(str(path)):
        os.unlink(str(path))
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
    except BaseException:
        os.unlink(str(path))
        raise


def _receipt_tmp(receipt):
    return receipt.with_name('.' + receipt.name + '.tmp')


def _write_receipt(receipt, item, key, binary):
    """The receipt, written whole or not at all (a temporary file renamed over it)."""
    text = json.dumps({'version': item['version'], 'archive_sha256': item['sha256'],
                       'binary_sha256': hashlib.sha256(binary).hexdigest(), 'pin': key}, indent=2) + '\n'
    tmp = _receipt_tmp(receipt)
    _write_new(tmp, text.encode('utf-8'))
    os.replace(str(tmp), str(receipt))


def _receipt(raw):
    """The receipt in the bytes ``raw``, or None when it is not one: no JSON, no object, or without its digests."""
    try:
        found = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        return None
    if not isinstance(found, dict) or not all(isinstance(found.get(field), str)
                                              for field in ('archive_sha256', 'binary_sha256')):
        return None
    return found


@contextmanager
def _service_lock(root):
    """Hold ``office-service.lock``, the lock an office service holds for its whole life; yields False when a service
    has it. It is made as the service makes it (office_service.py run), so none can start while it is held here."""
    import fcntl
    path = root/'office-service.lock'
    refused = f'{path} is %s: refused, and nothing was changed. Remove it by hand and prepare again'
    try:
        # A link in its place is never followed; O_NONBLOCK: nor is anything there waited for.
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SystemExit(refused % 'a symbolic link') from None
        if error.errno in (errno.EISDIR, errno.ENXIO):
            raise SystemExit(refused % 'not a regular file') from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SystemExit(refused % 'not a regular file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


#: What a trial of bd says. Only CANNOT is a reason to replace it.
STARTS, CANNOT, NO_ANSWER = 'starts', 'cannot start', 'no answer'
#: One trial: its answer, and in words why it is not STARTS.
Trial = namedtuple('Trial', 'answer why')
#: How long bd has to answer; every trial of it has this limit.
START_SECONDS = 60
#: The errors that say the program itself cannot be started here. Any other one (no memory, too many processes, the
#: file busy) says something about the machine at this moment.
_CANNOT_ERRORS = (errno.ENOEXEC, errno.ENOENT, errno.EACCES, errno.EPERM, errno.ELOOP, errno.ENOTDIR,
                  errno.ENAMETOOLONG, getattr(errno, 'ELIBBAD', errno.ENOEXEC))
#: The signals a program ends itself with when it cannot run on this processor or system. Any other one came from
#: outside, or from a limit of the machine.
_CANNOT_SIGNALS = tuple(getattr(signal, name) for name in ('SIGILL', 'SIGSEGV', 'SIGBUS', 'SIGFPE', 'SIGABRT', 'SIGSYS')
                        if hasattr(signal, name))


class NoAnswer(SystemExit):
    """bd did not answer when it was tried: nothing was replaced, and there is no sense in trying it once more now."""

    def __init__(self, path, why):
        super().__init__(no_answer(path, why, 'nothing was replaced; '))


def no_answer(path, why, kept=''):
    """The one sentence for a bd that did not answer. ``kept``: what is certain about the bd that was there."""
    return f'bd did not answer ({path}: {why}): {kept}run it again when the machine is less busy'


def _words(raw):
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', 'replace')
    return ' '.join((raw or '').split())[:600]


def tried(start):
    """The Trial of a bd that ``start()`` runs, with check=True and the limit START_SECONDS."""
    try:
        start()
    except subprocess.TimeoutExpired:
        return Trial(NO_ANSWER, f'no answer within {START_SECONDS} seconds')
    except subprocess.CalledProcessError as error:
        if error.returncode < 0 and -error.returncode not in _CANNOT_SIGNALS:
            return Trial(NO_ANSWER, f'signal {-error.returncode} ended it before it answered')
        return Trial(CANNOT, _words(error.stderr) or f'it ended with exit code {error.returncode} and said nothing')
    except OSError as error:
        return Trial(CANNOT if error.errno in _CANNOT_ERRORS else NO_ANSWER, f'it could not be started: {_plain(error)}')
    return Trial(STARTS, '')


def _starts(path):
    """Try the bd ``path`` with ``--version``, in a scratch folder of its own under TMPDIR: the Trial. A trial that
    could not be made is NO_ANSWER. For bd only: dolt knows ``version``, not ``--version``."""
    scratch = None
    # A TMPDIR that is set is the place, or the trial is not made: Python would look for another place by itself.
    place = os.environ.get('TMPDIR') or None
    try:
        try:
            place = place and os.path.abspath(place)           # it fails when the working folder is gone
            scratch = Path(tempfile.mkdtemp(prefix='orchestra-start-check-', dir=place))
            # A file, no pipe: a child that bd leaves behind cannot keep this waiting.
            said = open(str(scratch/'said'), 'w+b', buffering=0)
        except OSError as error:
            where = f' in {place}' if place else ''
            return Trial(NO_ANSWER, f'it could not be tried, no scratch folder can be made{where}: {_plain(error)}')
        with said:
            trial = tried(lambda: subprocess.run(
                [str(path), '--version'], stdout=subprocess.DEVNULL, stderr=said, stdin=subprocess.DEVNULL, check=True,
                timeout=START_SECONDS, cwd=str(scratch),
                env=dict(os.environ, HOME=str(scratch), BD_DISABLE_METRICS='1', DOLT_DISABLE_EVENT_FLUSH='1')))
            if trial.answer == CANNOT:
                said.seek(0)
                trial = trial._replace(why=_words(said.read(4000)) or trial.why)
            # Its working folder: without it, what bd did says nothing about bd, whatever its exit code.
            if trial.answer != NO_ANSWER and not os.path.isdir(str(scratch)):
                trial = Trial(NO_ANSWER, 'its scratch folder was removed while it was tried')
            return trial
    finally:
        for _ in range(50 if scratch else 0):
            shutil.rmtree(str(scratch), ignore_errors=True)
            if not scratch.exists():
                break
            time.sleep(0.1)


def _file_id(info):
    """Which file it is, and in which state: another one, or a changed one, has another id."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _existing(name, root, pins, at_hand):
    """The program ``name`` that is in the runtime, looked at now: None when there is none, else (the pin it is, whether
    its receipt was just written, and why, the _file_id of what was read). It gets mode 755, and a missing or damaged
    receipt when it is, byte for byte, the program of the archive at hand. Anything else is refused."""
    folder = _real_bin(root)
    dest, receipt = folder/name, folder/(name+'.receipt.json')
    # Both are looked at without following a link; anything but a regular file is refused.
    with _regular(name, dest) as program, _regular(name, receipt) as record:
        written = record.read() if record is not None else None
        if program is None:
            return None
        seen = _file_id(os.fstat(program.fileno()))            # before the read: a later change is never missed
        current = program.read()
        old = _receipt(written) if written is not None else None
        kept = [key for key, pin in pins.items() if old is not None and pin['sha256'] == old['archive_sha256']]
        if kept and hashlib.sha256(current).hexdigest() == old['binary_sha256']:
            _runnable(program)                                 # before it is tried: without its rights it cannot start
            return kept[0], None, seen
        # No receipt, a damaged one, or the one of the program before (a stop between a program and its receipt).
        hand = at_hand()
        if hand is None or hand[2] != current:
            if written is None:
                raise SystemExit(f'Refusing to replace unmanaged binary: {dest}; discard this deployment root and prepare a new one')
            if old is None:
                raise SystemExit(f'{name}: the receipt {receipt} is damaged, and {dest} is not the program of '
                                 'the archive at hand; discard this deployment root and prepare a new one')
            raise SystemExit(f'Binary/pin mismatch; use a new deployment root for upgrade: {dest}')
        _no_folder(_receipt_tmp(receipt))
        _runnable(program)
        _write_receipt(receipt, hand[1], hand[0], current)
        return hand[0], 'was missing and is written' if written is None else 'is written again', seen


def _other_build(key, pins, hand):
    """Whether ``hand``, the bd this release brings, is the other pinned build of the version of the pin ``key``."""
    return hand is not None and hand[0] != key and hand[1].get('version') == pins[key].get('version')


def _replace_bd(root, pins, at_hand, key, trial):
    """The bd with the pin ``key`` could not start in ``trial``: replace it by the other build this release brings, when
    that one starts. What decides is a second look and a second trial, made while office-service.lock is held, and it is
    held until the receipt is written. Only the file of that second look is replaced. Returns (pin, Trial) of the bd
    that is there afterwards."""
    dest = root/'bin'/'bd'
    with _service_lock(root) as free:
        if not free:
            print(f'bd: {dest} cannot start here and this release brings {at_hand()[0]}, but a service holds '
                  'this runtime: stop it and prepare again', flush=True)
            return key, trial
        found, hand = _existing('bd', root, pins, at_hand), at_hand()
        if found is None:
            raise SystemExit(f'bd: {dest} was removed at this moment: nothing was replaced. Prepare again')
        key, _, seen = found
        trial = _starts(dest)
        if trial.answer == NO_ANSWER:
            raise NoAnswer(dest, trial.why)
        if trial.answer == STARTS or not _other_build(key, pins, hand):
            return key, trial
        new, item, binary = hand
        receipt, tmp = dest.with_name('bd.receipt.json'), dest.with_name('.bd.new')
        _no_folder(tmp, _receipt_tmp(receipt))
        try:
            _write_new(tmp, binary, 0o755)
            said = _starts(tmp)
            if said.answer == STARTS:
                try:
                    now = _file_id(os.lstat(str(dest)))
                except OSError:
                    now = None
                if now != seen:
                    raise SystemExit(f'bd: {dest} was changed at this moment: nothing was replaced. Prepare again')
                os.replace(str(tmp), str(dest))
                _write_receipt(receipt, item, new, binary)
                print(f'bd: replaced {key}, which cannot start here, by {new} {item["version"]}', flush=True)
                return new, said
        finally:
            if os.path.lexists(str(tmp)):
                os.unlink(str(tmp))
    if said.answer == NO_ANSWER:
        raise NoAnswer(f'the {new} this release brings, tried because {dest} cannot start here', said.why)
    print(f'bd: {dest} cannot start here, and neither can the {new} this release brings; '
          'both are kept as they were', flush=True)
    return key, trial


def install(root, asset_dir=None):
    """Put the two pinned programs into the runtime ``root``, or check the ones that are there. Returns the Trial of the
    bd that is there now, when it was tried, else None: the caller need not start it once more. Raises NoAnswer when a
    bd that was tried did not answer."""
    if platform.system() != 'Linux' or platform.machine() not in ('x86_64', 'amd64'):
        raise SystemExit('This tested lockfile supports Linux x86_64 only.')
    root = Path(root).expanduser()
    _no_link(root)
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with runtime_lock(root):
        return _install(root, asset_dir)


def _install(root, asset_dir):
    lock = json.loads(Path(__file__).with_name('versions.json').read_text())
    folder = _real_bin(root)
    left = folder/'.bd.new'                                    # of a trial that was killed; never what runs
    if left.is_symlink() or os.path.lexists(str(left)) and not left.is_dir():      # a link goes, wherever it points
        os.unlink(str(left))
    trial = None
    for name in ('bd', 'dolt'):
        # A binary may have a second pinned archive, NAME_static (kittrial-5bb.161): "bd" is
        # upstream's release, which needs glibc 2.34, and "bd_static" the same version built
        # without cgo for older hosts. A release bundles one of them as vendor/NAME.tar.gz and
        # that one is installed; a download is always the first, the only one with a url.
        pins={key:lock[key] for key in (name,name+'_static') if key in lock}
        dest=folder/name
        receipt=folder/(name+'.receipt.json')
        local = Path(asset_dir) / (name + '.tar.gz') if asset_dir else None
        seen = []

        def at_hand():
            """(key, item, binary) of the archive this release brings, or None (kittrial-rzpl); read once."""
            if not seen:
                seen.append(read_hand())
            return seen[0]

        def read_hand():
            if local is None:
                return None
            try:
                data = local.read_bytes()
            except FileNotFoundError:
                raise SystemExit(f'{name}: the bundled archive {local} is missing: the release is incomplete. '
                                 'Install the release again') from None
            found = [key for key, pin in pins.items() if pin['sha256'] == hashlib.sha256(data).hexdigest()]
            if not found:
                return None
            return found[0], pins[found[0]], _member(name, pins[found[0]], data, local)
        found = _existing(name, root, pins, at_hand)
        if found is not None:
            key, why, _ = found
            if why is not None:
                print(f'{name}: verified existing {pins[key]["version"]} (its receipt {why})', flush=True)
                continue
            # kittrial-rzpl: a bd that cannot start here is replaced by the other pinned build of the
            # same version that this release brings, when that one starts; never while a service
            # holds the runtime, and never a bd that starts or that is only slow to answer. bd only: dolt has no
            # second build.
            if name == 'bd' and _other_build(key, pins, at_hand()):
                trial, before = _starts(dest), key
                if trial.answer == NO_ANSWER:
                    raise NoAnswer(dest, trial.why)
                if trial.answer == CANNOT:
                    key, trial = _replace_bd(root, pins, at_hand, key, trial)
                if key != before:
                    continue
            print(f'{name}: verified existing {pins[key]["version"]}'+('' if key==name else f' ({key})'),flush=True)
            continue
        if local is not None:
            try:
                data=local.read_bytes()
            except FileNotFoundError:
                raise SystemExit(f'{name}: the bundled archive {local} is missing: the release is incomplete. '
                                 'Install the release again') from None
        else:
            url = lock[name]['url']
            try:
                with urllib.request.urlopen(url, timeout=60) as response:
                    data=response.read()
            except (OSError, http.client.HTTPException) as error:
                raise SystemExit(f'{name}: the download of {url} failed ({type(error).__name__}: {_plain(error)})') from None
        found=[key for key,pin in pins.items() if pin['sha256']==hashlib.sha256(data).hexdigest() and (local is not None or key==name)]
        if not found: raise SystemExit(f'{name}: archive checksum mismatch')
        key=found[0];item=pins[key]
        binary=_member(name, item, data, local or lock[name]['url'])
        dest.parent.mkdir(parents=True,exist_ok=True)
        tmp=dest.with_suffix('.tmp')
        _no_folder(tmp, _receipt_tmp(receipt))
        _write_new(tmp, binary, 0o755); os.replace(str(tmp),str(dest))
        _write_receipt(receipt, item, key, binary)
        print(f'{name}: installed verified {item["version"]}'+('' if key==name else f' ({key})'),flush=True)
    return trial


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('--root',required=True)
    args = p.parse_args(argv)
    try:
        install(args.root)
    except OSError as error:
        what = getattr(error, 'filename', None)
        raise SystemExit('bootstrap: %s%s' % ('cannot use %s: ' % what if what else '', _plain(error))) from None


if __name__=='__main__':
    main()
