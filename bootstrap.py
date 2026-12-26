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


@contextmanager
def runtime_lock(root):
    """One prepare or bootstrap.py at a time in the runtime folder ``root``: an exclusive flock on the folder itself,
    so no file appears in it. It does not wait: the second one raises RuntimeBusy and changes nothing."""
    import fcntl
    fd = os.open(str(root), os.O_RDONLY | os.O_DIRECTORY)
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
        _LOCKED[key] = threading.get_ident()
        try:
            yield
        finally:
            del _LOCKED[key]
    finally:
        os.close(fd)


def _member(name, item, data, source):
    """The binary out of the pinned archive ``data``; one sentence when the archive cannot be read."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            member = archive.getmember(item['member'])
            if not member.isfile():
                raise SystemExit('Expected a regular binary member')
            return archive.extractfile(member).read()
    except (tarfile.TarError, EOFError, zlib.error, OSError, KeyError) as error:
        raise SystemExit(f'{name}: the archive {source} cannot be read: it is cut short or damaged ({_plain(error)}). '
                         'Install the release again') from None


def _regular(name, path):
    """(bytes, mode) of the regular file ``path``, or None when nothing is there. A link (also one that leads
    nowhere) and anything else that is no regular file is refused: it is never followed and gets no receipt."""
    refused = (f'{name}: {path} is %s, not a regular file: refused, and nothing was changed. Remove it by hand and '
               'prepare again')
    try:
        found = os.lstat(str(path))
    except FileNotFoundError:
        return None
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
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise SystemExit(refused % 'a special file')
        return handle.read(), stat.S_IMODE(opened.st_mode)


def _write_new(path, data, mode=None):
    """``data`` in a new file ``path``. What a killed run left under this name goes first; a link is not followed."""
    if os.path.lexists(str(path)):
        os.unlink(str(path))
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)
        if mode is not None:
            os.fchmod(handle.fileno(), mode)


def _write_receipt(receipt, item, key, binary):
    """The receipt, written whole or not at all (a temporary file renamed over it)."""
    text = json.dumps({'version': item['version'], 'archive_sha256': item['sha256'],
                       'binary_sha256': hashlib.sha256(binary).hexdigest(), 'pin': key}, indent=2) + '\n'
    tmp = receipt.with_name('.' + receipt.name + '.tmp')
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
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SystemExit(f'{path} is a symbolic link: refused, and nothing was changed. Remove it by hand and '
                             'prepare again') from None
        raise
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


#: What a try to start bd says. Only CANNOT is a reason to replace it.
STARTS, CANNOT, NO_ANSWER = 'starts', 'cannot start', 'no answer'
#: How long bd has to answer ``--version``.
START_SECONDS = 60
#: The errors that say the program itself cannot be started here. Any other one (no memory, too many processes, the
#: file busy) says something about the machine at this moment.
_CANNOT_ERRORS = (errno.ENOEXEC, errno.ENOENT, errno.EACCES, errno.EPERM, errno.ELOOP, errno.ENOTDIR,
                  getattr(errno, 'ELIBBAD', errno.ENOEXEC))


def _starts(path):
    """Try the bd ``path`` with ``--version``, in a scratch folder of its own under TMPDIR: STARTS, CANNOT, or
    NO_ANSWER when it did not answer in time or was ended from outside. For bd only: dolt knows ``version``, not
    ``--version``."""
    scratch = Path(tempfile.mkdtemp(prefix='orchestra-start-check-'))
    try:
        done = subprocess.run([str(path), '--version'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, timeout=START_SECONDS, cwd=str(scratch),
                              env=dict(os.environ, HOME=str(scratch), BD_DISABLE_METRICS='1',
                                       DOLT_DISABLE_EVENT_FLUSH='1'))
        if done.returncode in (-signal.SIGKILL, -signal.SIGTERM, -signal.SIGINT, -signal.SIGHUP):
            return NO_ANSWER
        return STARTS if done.returncode == 0 else CANNOT
    except subprocess.TimeoutExpired:
        return NO_ANSWER
    except OSError as error:
        return CANNOT if error.errno in _CANNOT_ERRORS else NO_ANSWER
    finally:
        for _ in range(50):
            shutil.rmtree(str(scratch), ignore_errors=True)
            if not scratch.exists():
                break
            time.sleep(0.1)


def _replace_bd(root, dest, receipt, hand, kept):
    """Replace the bd ``dest``, which cannot start here, by the other build ``hand`` when that one starts. The service's
    lock is held from the first look until the receipt is written. Returns whether it was replaced."""
    key, item, binary = hand
    with _service_lock(root) as free:
        if not free:
            print(f'bd: {dest} cannot start here and this release brings {key}, but a service holds '
                  'this runtime: stop it and prepare again', flush=True)
            return False
        tmp = dest.with_name('.bd.new')
        _write_new(tmp, binary, 0o755)
        said = _starts(tmp)
        if said == STARTS:
            os.replace(str(tmp), str(dest))
            _write_receipt(receipt, item, key, binary)
            print(f'bd: replaced {kept}, which cannot start here, by {key} {item["version"]}', flush=True)
            return True
        tmp.unlink()
    if said == NO_ANSWER:
        print(f'bd: {dest} cannot start here, and the {key} this release brings did not answer in time '
              f'({START_SECONDS} seconds): the bd that is there is kept; prepare again when the machine is less busy',
              flush=True)
    else:
        print(f'bd: {dest} cannot start here, and neither can the {key} this release brings; '
              'both are kept as they were', flush=True)
    return False


def install(root, asset_dir=None):
    if platform.system() != 'Linux' or platform.machine() not in ('x86_64', 'amd64'):
        raise SystemExit('This tested lockfile supports Linux x86_64 only.')
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    with runtime_lock(root):
        _install(root, asset_dir)


def _install(root, asset_dir):
    lock = json.loads(Path(__file__).with_name('versions.json').read_text())
    for name in ('bd', 'dolt'):
        # A binary may have a second pinned archive, NAME_static (kittrial-5bb.161): "bd" is
        # upstream's release, which needs glibc 2.34, and "bd_static" the same version built
        # without cgo for older hosts. A release bundles one of them as vendor/NAME.tar.gz and
        # that one is installed; a download is always the first, the only one with a url.
        pins={key:lock[key] for key in (name,name+'_static') if key in lock}
        dest=root/'bin'/name
        receipt=root/'bin'/(name+'.receipt.json')
        local = Path(asset_dir) / (name + '.tar.gz') if asset_dir else None

        def at_hand():
            """(key, item, binary) of the archive this release brings, or None (kittrial-rzpl)."""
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
        # kittrial-rzpl: both are looked at without following a link; anything but a regular file is refused.
        program, written = _regular(name, dest), _regular(name, receipt)
        if program is not None:
            current, mode = program
            old = _receipt(written[0]) if written is not None else None
            kept = [key for key, pin in pins.items() if old is not None and pin['sha256'] == old['archive_sha256']]
            if not kept or hashlib.sha256(current).hexdigest() != old['binary_sha256']:
                # kittrial-rzpl: no receipt, a damaged one, or the one of the program before (a stop between a
                # program and its receipt). The program gets its receipt only when it is, byte for byte, the
                # program of the archive at hand.
                hand = at_hand()
                if hand is None or hand[2] != current:
                    if written is None:
                        raise SystemExit(f'Refusing to replace unmanaged binary: {dest}; discard this deployment root and prepare a new one')
                    if old is None:
                        raise SystemExit(f'{name}: the receipt {receipt} is damaged, and {dest} is not the program of '
                                         'the archive at hand; discard this deployment root and prepare a new one')
                    raise SystemExit(f'Binary/pin mismatch; use a new deployment root for upgrade: {dest}')
                if mode != 0o755:
                    os.chmod(str(dest), 0o755)
                _write_receipt(receipt, hand[1], hand[0], current)
                why = 'was missing and is written' if written is None else 'is written again'
                print(f'{name}: verified existing {hand[1]["version"]} (its receipt {why})', flush=True)
                continue
            if mode != 0o755:                                  # before it is tried: without its rights it cannot start
                os.chmod(str(dest), 0o755)
            # kittrial-rzpl: a bd that cannot start here is replaced by the other pinned build of the
            # same version that this release brings, when that one starts; never while a service
            # holds the runtime, and never a bd that starts or that is only slow to answer. bd only: dolt has no
            # second build.
            hand = at_hand() if name == 'bd' else None
            if hand is not None and hand[0] != kept[0] and hand[1].get('version') == pins[kept[0]].get('version'):
                said = _starts(dest)
                if said == CANNOT and _replace_bd(root, dest, receipt, hand, kept[0]):
                    continue
                if said == NO_ANSWER:
                    print(f'bd: {dest} did not answer in time ({START_SECONDS} seconds): it is kept as it is, and '
                          f'not replaced by the {hand[0]} this release brings', flush=True)
            print(f'{name}: verified existing {pins[kept[0]]["version"]}'+('' if kept[0]==name else f' ({kept[0]})'),flush=True)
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
        _write_new(tmp, binary, 0o755); os.replace(str(tmp),str(dest))
        _write_receipt(receipt, item, key, binary)
        print(f'{name}: installed verified {item["version"]}'+('' if key==name else f' ({key})'),flush=True)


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
