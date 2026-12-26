#!/usr/bin/env python3
"""Install only the two digest-pinned binaries into an explicit deployment root."""
import argparse
import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path


def _member(name, item, data, source):
    """The binary out of the pinned archive ``data``; one sentence when the archive cannot be read."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            member = archive.getmember(item['member'])
            if not member.isfile():
                raise SystemExit('Expected a regular binary member')
            return archive.extractfile(member).read()
    except (tarfile.TarError, EOFError, zlib.error, OSError, KeyError) as error:
        raise SystemExit(f'{name}: the archive {source} cannot be read: it is cut short or damaged ({error}). '
                         'Install the release again') from None


def _write_receipt(receipt, item, key, binary):
    """The receipt, written whole or not at all (a temporary file renamed over it)."""
    text = json.dumps({'version': item['version'], 'archive_sha256': item['sha256'],
                       'binary_sha256': hashlib.sha256(binary).hexdigest(), 'pin': key}, indent=2) + '\n'
    tmp = receipt.with_name('.' + receipt.name + '.tmp')
    tmp.write_text(text)
    os.replace(tmp, receipt)


def _service_holds(root):
    """Whether an office service holds this runtime (its lock, ``office-service.lock``, is taken)."""
    lock = root/'office-service.lock'
    if not lock.is_file():
        return False
    import fcntl
    fd = os.open(str(lock), os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _starts(path, root):
    """Whether the program ``path`` starts here: ``--version`` from a scratch folder of its own."""
    scratch = Path(tempfile.mkdtemp(prefix='.start-check-', dir=str(root)))
    try:
        done = subprocess.run([str(path), '--version'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, timeout=60, cwd=str(scratch),
                              env=dict(os.environ, HOME=str(scratch), BD_DISABLE_METRICS='1',
                                       DOLT_DISABLE_EVENT_FLUSH='1'))
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        for _ in range(50):
            shutil.rmtree(str(scratch), ignore_errors=True)
            if not scratch.exists():
                break
            time.sleep(0.1)


def install(root, asset_dir=None):
    if platform.system() != 'Linux' or platform.machine() not in ('x86_64', 'amd64'):
        raise SystemExit('This tested lockfile supports Linux x86_64 only.')
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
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
        if dest.exists():
            current = dest.read_bytes()
            if not receipt.exists():
                # kittrial-rzpl: a stop between the program and its receipt. The program gets its
                # receipt only when it is, byte for byte, the program of the archive at hand.
                hand = at_hand()
                if hand is None or hand[2] != current:
                    raise SystemExit(f'Refusing to replace unmanaged binary: {dest}; discard this deployment root and prepare a new one')
                _write_receipt(receipt, hand[1], hand[0], current)
                print(f'{name}: verified existing {hand[1]["version"]} (its receipt was missing and is written)', flush=True)
                continue
            from regular_file import read_regular_text
            old=json.loads(read_regular_text(receipt))
            kept=[key for key,pin in pins.items() if pin['sha256']==old['archive_sha256']]
            if not kept or hashlib.sha256(current).hexdigest()!=old['binary_sha256']:
                # A stop between a replaced program and its new receipt (below) leaves the program
                # of the archive at hand under the old receipt: it gets its own receipt.
                hand = at_hand()
                if hand is None or hand[2] != current:
                    raise SystemExit(f'Binary/pin mismatch; use a new deployment root for upgrade: {dest}')
                _write_receipt(receipt, hand[1], hand[0], current)
                print(f'{name}: verified existing {hand[1]["version"]} (its receipt is written again)', flush=True)
                continue
            # kittrial-rzpl: a bd that cannot start here is replaced by the other pinned build of the
            # same version that this release brings, when that one starts; never while a service
            # holds the runtime, and never a bd that starts.
            hand = at_hand() if local is not None else None
            if (hand is not None and hand[0] != kept[0] and hand[1].get('version') == pins[kept[0]].get('version')
                    and not _starts(dest, root)):
                if _service_holds(root):
                    print(f'{name}: {dest} cannot start here and this release brings {hand[0]}, but a service holds '
                          f'this runtime: stop it and prepare again', flush=True)
                else:
                    tmp = dest.with_name('.' + name + '.new')
                    tmp.write_bytes(hand[2]); tmp.chmod(0o755)
                    if _starts(tmp, root):
                        os.replace(tmp, dest)
                        _write_receipt(receipt, hand[1], hand[0], hand[2])
                        print(f'{name}: replaced {kept[0]}, which cannot start here, by {hand[0]} {hand[1]["version"]}',
                              flush=True)
                        continue
                    tmp.unlink()
                    print(f'{name}: {dest} cannot start here, and neither can the {hand[0]} this release brings; '
                          'both are kept as they were', flush=True)
            print(f'{name}: verified existing {pins[kept[0]]["version"]}'+('' if kept[0]==name else f' ({kept[0]})'),flush=True)
            continue
        if local is not None:
            try:
                data=local.read_bytes()
            except FileNotFoundError:
                raise SystemExit(f'{name}: the bundled archive {local} is missing: the release is incomplete. '
                                 'Install the release again') from None
        else:
            with urllib.request.urlopen(lock[name]['url'], timeout=60) as response:
                data=response.read()
        found=[key for key,pin in pins.items() if pin['sha256']==hashlib.sha256(data).hexdigest() and (local is not None or key==name)]
        if not found: raise SystemExit(f'{name}: archive checksum mismatch')
        key=found[0];item=pins[key]
        binary=_member(name, item, data, local or lock[name]['url'])
        dest.parent.mkdir(parents=True,exist_ok=True)
        tmp=dest.with_suffix('.tmp')
        tmp.write_bytes(binary); tmp.chmod(0o755); os.replace(tmp,dest)
        _write_receipt(receipt, item, key, binary)
        print(f'{name}: installed verified {item["version"]}'+('' if key==name else f' ({key})'),flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',required=True)
    install(p.parse_args().root)
