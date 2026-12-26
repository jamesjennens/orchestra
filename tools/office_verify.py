#!/usr/bin/env python3
"""Read-only UAT verification record for an installed office service."""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('office_verify.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer; on an office installation that is the bundled interpreter, INSTALL_ROOT/current/python-runtime/....\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import json
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import office_service
from version import report


def bundled_bd(root, kit):
    """Which pinned bd the runtime carries, and whether it starts on this host (kittrial-5bb.161)."""
    import subprocess
    found = {'pin': None, 'starts': False, 'says': None}
    try:
        from admin import read_regular_text
        receipt = json.loads(read_regular_text(Path(root)/'bin'/'bd.receipt.json'))
        lock = json.loads((Path(kit)/'versions.json').read_text(encoding='utf-8'))
        found['pin'] = next((key for key in ('bd', 'bd_static') if isinstance(lock.get(key), dict)
                             and lock[key].get('sha256') == receipt.get('archive_sha256')), None)
    except (OSError, ValueError):
        pass
    try:
        done = subprocess.run([str(Path(root)/'bin'/'bd'), '--version'], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=60)
        lines = [line.strip() for line in done.stdout.decode('utf-8', 'replace').split('\n') if line.strip()]
        found['starts'] = done.returncode == 0
        found['says'] = (lines[0] if done.returncode == 0 else lines[-1])[:200] if lines else None
    except (OSError, subprocess.TimeoutExpired) as error:
        found['says'] = str(error)[:200]
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install-root', required=True)
    parser.add_argument('--root', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--config', help='the private office service JSON, to ask the listener it configures '
                                         '(without it: plain HTTP on 127.0.0.1)')
    args = parser.parse_args(argv)
    # kittrial-rzpl: an install root that does not exist, or a release that cannot be read, is one sentence and
    # exit 1, never a traceback.
    install_root = Path(args.install_root).expanduser().resolve()
    if not install_root.is_dir():
        print('office-verify: the install root %s does not exist (or is not a folder): name the folder the release '
              'was installed in' % install_root, file=sys.stderr)
        return 1
    current = install_root/'current'
    try:
        release = current.resolve(strict=True)
        manifest = json.loads((release/'manifest.json').read_text(encoding='utf-8'))
        if not isinstance(manifest, dict):
            raise ValueError('its manifest is not a JSON object')
        if office_service.unfinished(office_service.private_root(args.root)):
            raise ValueError(office_service.unfinished(office_service.private_root(args.root)))
    except OSError as error:
        print('office-verify: %s cannot be read (%s): is a release installed there?'
              % (getattr(error, 'filename', None) or current, error.strerror or error), file=sys.stderr)
        return 1
    except ValueError as error:
        print('office-verify: %s' % error, file=sys.stderr)
        return 1
    kit = release/'kit'
    provenance = report(kit)
    if (provenance['source_commit'] != manifest.get('source_commit') or
            provenance['build_id'] != manifest.get('build_id')):
        raise SystemExit('Installed release provenance does not match the manifest')
    # A bad --config is one line naming the file and exit 1, never a traceback
    # (kittrial-5bb.168 item 3): service_config names the file for a missing, unreadable,
    # refused (a directory, a dangling symlink) or not-JSON file.
    try:
        settings = office_service.service_config(args.config) if args.config else None
    except (OSError, ValueError, RuntimeError) as error:
        print('office-verify: %s' % error, file=sys.stderr)
        return 1
    served = office_service.listener(settings, args.port)
    line, code = office_service.health(office_service.private_root(args.root), args.port, settings)
    record = {'schema_version': 1, 'release': manifest['build_id'],
              'source_commit': manifest['source_commit'],
              'kit_version': provenance['version'],
              'python': platform.python_version(),
              'system': platform.system(), 'machine': platform.machine(),
              'libc': platform.libc_ver(), 'health': line, 'health_exit': code,
              'listener': {'shape': served['shape'], 'host': served['host'], 'port': served['port'],
                           'public_url': served['public_url']},
              'bd': bundled_bd(office_service.private_root(args.root), kit)}
    print(json.dumps(record, sort_keys=True))
    return code or (0 if record['bd']['starts'] else 1)


if __name__ == '__main__':
    sys.exit(main())
