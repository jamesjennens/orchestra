"""office-install/orc.sh, the office helper script (kittrial-kmzx, office Orchestra on two machines).

orc.sh is a POSIX sh script, so these tests run it under ``sh`` in a temporary folder with a fake
install tree (a fake ``admin.py``, ``office_service.py`` and ``office_verify.py`` behind a fake
``python3.12``), and with a fake ``ssh``, ``systemctl`` and ``loginctl`` first on PATH. Nothing
here touches a real service, host, key or web-state file: the "spare" is a second temporary folder
that the fake ``ssh`` runs commands in.

The script under test is office-install/orc.sh, or the file named by ORC_SH_UNDER_TEST (the mutant
runner, tests/office_orc_sh_mutants.py, points it at mutated copies).
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
INSTALL_DIR = KIT / 'office-install'
ORC = Path(os.environ.get('ORC_SH_UNDER_TEST') or INSTALL_DIR / 'orc.sh')
README = INSTALL_DIR / 'README.md'
# The shell orc.sh runs under: sh (dash on Debian-family hosts), or e.g. bash, as RHEL's sh is (ORC_SH_SHELL).
SH = os.environ.get('ORC_SH_SHELL') or shutil.which('sh')


def root_here():
    """CI addendum W-03: whether this runs as root; False where the host has no POSIX user ids (Windows). Safe at
    import time (it is used in skip decorators): it calls nothing that a host may lack."""
    geteuid = getattr(os, 'geteuid', None)
    return callable(geteuid) and geteuid() == 0


def setUpModule():
    # CI addendum W-01: every test here drives office-install/orc.sh through a POSIX shell and POSIX tools
    # (tar, sha256sum, find, a fake systemctl and ssh written as shell scripts, fifos, /proc). Windows has none.
    if not (os.name == 'posix' and SH):
        raise unittest.SkipTest('orc.sh needs a POSIX shell (sh) and POSIX tools; this host has none')
STAMP_RE = re.compile(r'^[0-9]{8}T[0-9]{6}Z$')

FAKE_ADMIN = r'''
import hashlib, json, os, shutil, sys, time
from pathlib import Path

# kittrial-kmzx r2 (T1/T2): the fake kit's records have the real shape, and orc.sh checks them with the REAL
# kit's validators (validate_backup_status, validate_backup_copy_run), which this module hands through.
REAL_KIT = @REAL_KIT@
PAIR = ('http-state.json', 'http-state.json.records.sqlite3')
SPARSE_PAST = 64 * 1024 * 1024


def _real():
    import importlib.util
    if REAL_KIT not in sys.path:
        sys.path.insert(0, REAL_KIT)
    spec = importlib.util.spec_from_file_location('kit_real_admin', os.path.join(REAL_KIT, 'admin.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_backup_status(record):
    return _real().validate_backup_status(record)


def validate_backup_copy_run(record):
    return _real().validate_backup_copy_run(record)


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    fake = Path(os.environ['FAKE_DIR'])
    with open(fake / 'calls.log', 'a') as log:
        log.write('admin ' + ' '.join(sys.argv[1:]) + '\n')
    args = sys.argv[1:]
    root = Path(args[args.index('--root') + 1])
    cmd = args[args.index('--root') + 2:]

    def names(f):
        p = fake / f
        return [n for n in p.read_text().split() if n] if p.is_file() else []

    def flag(name):
        return (fake / name).exists()

    def padding(name):
        # kittrial-f3bu3: spaces after a record: valid JSON still, and larger than a bound the test made small.
        return ' ' * int((fake / name).read_text()) if (fake / name).is_file() else ''

    if cmd[:1] in (['add-project'], ['finish-project'], ['remove-creation']):
        # kittrial-f3bu3: whether orc.lock is held while the kit changes the runtime.
        import fcntl
        with open(root.parent / 'orc.lock', 'a') as lock, open(fake / 'lock.log', 'a') as log:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                log.write(cmd[0] + ' free\n')
            except OSError:
                log.write(cmd[0] + ' held\n')
        print('%s %s (fixture)' % tuple(cmd[:2]))
        sys.exit(0)
    projects = names('projects')
    incomplete = set(names('incomplete'))
    skip = set(names('skip')) | incomplete
    backups = root / 'backups'
    if cmd[:2] == ['backup', '--all']:
        backups.mkdir(parents=True, exist_ok=True)
        entries = []
        for n in projects:
            if n in incomplete:
                print('project %s: backup failed' % n, file=sys.stderr)
                entries.append({'name': n, 'status': 'skipped', 'reason': 'backup failed (fixture)'})
                continue
            # The kit's own check (admin.py validate_backup_target): a project keeps the absolute backup target
            # it was given at restore, and its backup refuses when that is not this runtime's backups/NAME.
            target = root / 'projects' / n / 'backup-target'
            if target.is_file() and target.read_text() != str(backups / n):
                print('project %s: backup target %s is not %s' % (n, target.read_text(), backups / n), file=sys.stderr)
                entries.append({'name': n, 'status': 'failed', 'reason': 'backup target outside this runtime'})
                continue
            (backups / n).mkdir(exist_ok=True)
            native = backups / n / 'native.bin'
            native.write_bytes(os.urandom(64))
            os.chmod(str(native), 0o755)                                  # a native file with an executable bit
            os.utime(str(native), ns=(1766400000123456789, 1766400000123456789))   # a sub-second mtime
            (backups / n / 'SHA256SUMS').write_text('a nested file of that name, inside the native backup\n')
            (backups / (n + '.coordination.json')).write_text(json.dumps({'project': n, 'r': os.urandom(4).hex()}))
            entries.append({'name': n, 'status': 'complete', 'completed_at': now(),
                            'pair': {'native': 'backups/' + n, 'coordination': 'backups/' + n + '.coordination.json'}})
        if flag('no-http'):
            http = {'status': 'absent'}
        elif flag('http-absent-with-files'):
            # kittrial-kmzx r3 item 11 (A-R2-02): the pair is there and listed, but the record says absent.
            (backups / PAIR[0]).write_text('{"schema_version":1,"fixture":true}')
            (backups / PAIR[1]).write_bytes(b'fixture records')
            http = {'status': 'absent', 'path': str(root / PAIR[0]),
                    'files': [{'name': f, 'bytes': (backups / f).stat().st_size} for f in PAIR]}
        else:
            (backups / PAIR[0]).write_text('{"schema_version":1,"fixture":true}')
            (backups / PAIR[1]).write_bytes(b'fixture records')
            if flag('records-bytes'):
                # kittrial-kmzx r4 A-R3-01: a records file of the size named, up to 64 MiB written out, past that a
                # sparse file of zeros (the test of the bound never writes it out).
                size = int((fake / 'records-bytes').read_text())
                with open(str(backups / PAIR[1]), 'wb') as handle:
                    if size > SPARSE_PAST:
                        handle.truncate(size)
                    else:
                        handle.write((b'fixture records ' * (size // 16 + 1))[:size])
            http = {'status': 'complete', 'path': str(root / PAIR[0]), 'origin': 'default',
                    'files': [{'name': f, 'bytes': (backups / f).stat().st_size} for f in PAIR]}
            if flag('http-degraded'):        # both files there, but the backup says the web state is degraded
                http['status'] = 'degraded'
                http['reason'] = 'the records file changed while it was copied (fixture)'
        bad = [e for e in entries if e['status'] != 'complete']
        record = {'schema_version': 1, 'scope': 'all', 'generated_at': now(),
                  'status': 'incomplete' if bad else 'complete', 'projects': entries, 'http_state': http}
        (backups / 'backup-status.json').write_text(json.dumps(record) + padding('status-padding'))
        sys.exit(1 if bad else 0)
    if cmd[:1] == ['backup-status']:
        record = json.loads((backups / 'backup-status.json').read_text())
        print(json.dumps(record))
        if '--require-complete' in cmd and record['status'] != 'complete':
            sys.exit('backup-status: not every project has a complete backup pair on disk: '
                     + '; '.join('%s: %s' % (e['name'], e['status']) for e in record['projects']
                                 if e['status'] != 'complete'))
        sys.exit(0)
    if cmd[:1] == ['backup-copy']:
        dest = Path(cmd[1]); dest.mkdir(parents=True, exist_ok=True)
        copied, skipped = [], []
        drop = set(names('copy-drops'))      # a run record that says complete but leaves a project out (O10)
        for n in projects:
            if n in skip:
                skipped.append({'name': n, 'reason': 'not complete'})
                continue
            shutil.copytree(str(backups / n), str(dest / n))
            shutil.copy2(str(backups / (n + '.coordination.json')), str(dest / (n + '.coordination.json')))
            if n not in drop:
                copied.append({'name': n, 'generation': {'completed_at': now(),
                                                         'coordination_sha256': sha(dest / (n + '.coordination.json'))}})
        http = []
        if flag('backup-during-copy'):
            # kittrial-kmzx r3 item 7: another backup replaces one half of the web-state pair (same size, other
            # bytes) after this ship's backup finished and before its copy reads it.
            records = backups / PAIR[1]
            records.write_bytes(bytes(reversed(records.read_bytes())))
        if flag('backup-during-copy-tail'):
            # kittrial-kmzx r4 A-R3-01: as backup-during-copy, but only the last byte changes (past the first 64 KiB
            # when the file is larger).
            records = backups / PAIR[1]
            data = bytearray(records.read_bytes())
            data[-1] ^= 0xff
            records.write_bytes(bytes(data))
        for f in PAIR:
            if (backups / f).is_file():      # whichever are present, as the kit does: a leftover too
                if (backups / f).stat().st_size > SPARSE_PAST:
                    with open(str(dest / f), 'wb') as handle:     # the fixture's own sparse file, copied sparse
                        handle.truncate((backups / f).stat().st_size)
                else:
                    shutil.copy2(str(backups / f), str(dest / f))
                os.chmod(str(dest / f), 0o600)
                http.append({'name': f, 'bytes': (dest / f).stat().st_size})
        if flag('backup-after-copy'):
            # kittrial-kmzx r4 A-R3-03 (M3a): another backup replaces one half of the pair after the copy has read it,
            # so the copy matches what ship measured before, and the source no longer does.
            records = backups / PAIR[1]
            records.write_bytes(bytes(reversed(records.read_bytes())))
        full = None
        if not skipped:
            shutil.copy2(str(backups / 'backup-status.json'), str(dest / 'backup-status.json'))
            full = {'name': 'backup-status.json', 'sha256': sha(dest / 'backup-status.json')}
        run = {'schema_version': 1, 'kind': 'backup-copy-run', 'status': 'partial' if skipped else 'complete',
               'generated_at': now(), 'all_or_nothing': False, 'copied': copied, 'skipped': skipped,
               'full_record': full, 'note': 'fixture run record', 'http_state': http}
        (dest / 'backup-copy-run.json').write_text(json.dumps(run) + padding('run-padding'))
        if flag('unreadable-copy'):
            os.chmod(str(dest / projects[0] / 'native.bin'), 0)
        for n in sorted(skip):
            print('backup-copy skipped %s: not complete' % n, file=sys.stderr)
        sys.exit('backup-copy copied %d project(s) and skipped %d' % (len(copied), len(skipped)) if skipped else 0)
    deployment = root / 'deployment.private.json'

    def settings():
        try:
            data = json.loads(deployment.read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None
    if cmd[:2] == ['operators', 'list']:
        # kittrial-rzpl: the operators this runtime lists, once a restore wrote them; else the fixture's.
        data = settings()
        print(json.dumps({'operators': data['operators'] if data and 'operators' in data else names('operators')}))
        sys.exit(0)
    if cmd[:1] == ['installation-rule']:
        # kittrial-rzpl: as admin.py installation-rule: the host rule in deployment.private.json, on only.
        data = settings()
        if data is None:
            sys.exit('Deployment is not installed; run prepare first')
        if cmd[1] == 'status':
            print(json.dumps({'rule': 'independent_approval', 'on': data.get('independent_approval') is True}))
            sys.exit(0)
        if cmd[1] == 'on' and '--by' in cmd:
            if flag('installation-rule-fails'):
                sys.exit('installation-rule: the deployment lock is held (fixture)')
            if data.get('independent_approval') is not True:
                data['independent_approval'] = True
                data.setdefault('coordinator_rules_audit', []).append(
                    {'actor': cmd[cmd.index('--by') + 1], 'rule': 'independent_approval', 'action': 'on'})
                deployment.write_text(json.dumps(data))
            print(json.dumps({'on': True}))
            sys.exit(0)
        sys.exit(2)
    if cmd[:1] == ['backup-schedule']:
        sys.exit(0)
    if cmd[:1] == ['restore-new']:
        if '--help' in cmd:
            print('usage: admin.py restore-new project destination [--restore-http-state] [--credentials {keep,revoke}]'
                  + (' [--same-name]' if (fake / 'same-name').is_file() else ''))
            sys.exit(0)
        if '--same-name' in cmd and not (fake / 'same-name').is_file():
            print('admin.py: error: unrecognized arguments: --same-name', file=sys.stderr); sys.exit(2)
        src, dst = cmd[1], cmd[2]
        if not (backups / src).is_dir():
            sys.exit('Source backup missing')
        if src in names('restore-fail'):
            sys.exit('restore of %s failed (fixture)' % src)
        if src in names('restore-exit'):
            print('restored %s, and something after it was not done (fixture)' % src)
            sys.exit(int((fake / 'restore-exit-code').read_text()))
        if src in names('restore-hang'):
            (fake / 'restore-started').write_text(src)
            time.sleep(60)
        swap = fake / 'swap-scratch'
        if swap.is_file() and 'drill-scratch' in str(root):
            # The drill's scratch folder is swapped for a symbolic link while the drill runs.
            scratch = root.parent
            os.rename(str(scratch), str(scratch) + '.moved')
            os.symlink(swap.read_text().strip(), str(scratch))
            swap.unlink()
        (root / 'projects' / dst).mkdir(parents=True)
        (root / 'projects' / dst / 'restored-from').write_text(str(backups / src))
        # What the kit persists at restore with absolute paths: the project's backup target (re-pointed to this
        # root's backups/NAME) and the rows, written into the database folder that server.json names.
        (root / 'projects' / dst / 'backup-target').write_text(str(backups / dst))
        if (root / 'server.json').is_file():
            data = Path(json.loads((root / 'server.json').read_text())['data_dir']) / dst
            data.mkdir(parents=True, exist_ok=True)
            (data / 'rows').write_text('the rows of %s\n' % src)
        if '--restore-http-state' in cmd:
            print('HTTP state restored; came back enabled since the copy: agent fixture-agent (fixture)')
        print('restored %s into %s' % (src, dst))
        recorded = names('backup-operators')
        if '--restore-operators' in cmd and recorded:
            # kittrial-rzpl: as restore_authority does: the operators the backup records, re-granted with the reason.
            if flag('regrant-busy'):
                print('NOT re-granted (fixture): the deployment lock is held; run  admin.py operators add ' + recorded[0])
                sys.exit(3)
            data = settings() or {}
            data['operators'] = list(data.get('operators', [])) + [n for n in recorded if n not in data.get('operators', [])]
            data.setdefault('authority_audit', []).append({'reason': cmd[cmd.index('--reason') + 1] if '--reason' in cmd else None})
            deployment.write_text(json.dumps(data))
            print('Re-granted operator allowlist entries from the backup (--restore-operators): ' + ', '.join(recorded))
        elif recorded:
            print('NOT restored: the backup records operator allowlist entries this host does not list: ' + ', '.join(recorded))
        sys.exit(0)
    print('fake admin.py: unexpected command %r' % cmd, file=sys.stderr)
    sys.exit(2)


if __name__ == '__main__':
    main()
'''.replace('@REAL_KIT@', repr(str(KIT)))

FAKE_SERVICE = r'''
# (allow_plaintext_on_network: this fake release supports MODE=https and MODE=http too; approval_by_another_party:
# and OWN_PARTY_RULE=on)
import json, os, sys
from pathlib import Path
REAL_KIT = @REAL_KIT@


def read_pids_for(root):
    path = Path(os.environ['FAKE_DIR']) / 'run-pids'
    return [line for line in (path.read_text().splitlines() if path.is_file() else [])
            if line.partition(' ')[2] == str(root)]


with open(Path(os.environ['FAKE_DIR']) / 'calls.log', 'a') as log:
    log.write('office_service ' + ' '.join(sys.argv[1:]) + '\n')
if sys.argv[1:2] == ['health']:
    # Dolt reads server.json (prepare writes it with absolute paths): the database is up only when the data folder
    # it names is this runtime's own (kittrial-kmzx r2, O1).
    root = Path(sys.argv[sys.argv.index('--root') + 1])
    server = root / 'server.json'
    db = 'up'
    if server.is_file():
        settings = json.loads(server.read_text())
        if settings.get('data_dir') != str(root / 'data') or not (root / 'data').is_dir():
            db = 'down'
    web = 'up'
    logs = root.parent / 'logs'
    if (Path(os.environ['FAKE_DIR']) / 'run-hard').is_file() and (logs / 'warm-up.pid').is_file():
        # kittrial-q2yk: a drill's scratch service (its warm-up has ended) is up only once it has its two children.
        warm = (logs / 'warm-up.pid').read_text().strip()
        if not os.path.exists('/proc/%s' % warm) and not (logs / 'hard-ready').is_file():
            web = 'down'
    print('version=fixture db=%s web=%s' % (db, web))
if sys.argv[1:2] == ['run']:
    import time
    # kittrial-kmzx r3 items 4/5: as office_service.py run does, the supervisor holds <root>/office-service.lock
    # (flock, exclusive, not waiting) for its whole life; its pid and root are logged for the tests.
    import fcntl
    run_root = Path(sys.argv[sys.argv.index('--root') + 1])
    slow = Path(os.environ['FAKE_DIR']) / 'slow-lock'
    if slow.is_file():
        # kittrial-kmzx r4c (R4-N7): the service runs (its argv is right), but takes its runtime lock only later.
        (Path(os.environ['FAKE_DIR']) / 'slow-lock-started').write_text(str(os.getpid()))
        time.sleep(float(slow.read_text()))
        (Path(os.environ['FAKE_DIR']) / 'slow-lock-ended').write_text('')
    lock_fd = os.open(str(run_root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit('Office service is already running for this runtime')
    with open(Path(os.environ['FAKE_DIR']) / 'run-pids', 'a') as pids:
        pids.write('%d %s\n' % (os.getpid(), run_root))
    # kittrial-rzpl: which approval rule the data folder had when this service started.
    try:
        rule = 'on' if json.loads((run_root / 'deployment.private.json').read_text()).get('independent_approval') is True else 'off'
    except (OSError, ValueError, AttributeError):
        rule = 'unreadable'
    with open(Path(os.environ['FAKE_DIR']) / 'run-rules', 'a') as rules:
        rules.write('%s %s\n' % (run_root, rule))
    add = Path(os.environ['FAKE_DIR']) / 'run-adds-file'
    if add.is_file():
        # kittrial-kmzx r3 item 6: an unlisted file appears in a stored copy after take-over or the drill chose it.
        (Path(add.read_text().strip()) / 'added-after-selection.bin').write_bytes(b'not in SHA256SUMS')
        add.unlink()
    alter = Path(os.environ['FAKE_DIR']) / 'run-alters-file'
    if alter.is_file():
        # A stored copy changes after take-over selected it, while the warm-up runs (O11: checked again in place).
        with open(alter.read_text().strip(), 'ab') as handle:
            handle.write(b'changed after it was selected')
        alter.unlink()
    hard = Path(os.environ['FAKE_DIR']) / 'run-hard'
    if hard.is_file() and len(read_pids_for(run_root)) > 1:
        # kittrial-q2yk: the drill's scratch service (a later run on its root than the warm-up) has a database and a
        # web child, started as the real supervisor starts them (the REAL kit's office_dolt.spawn_process: their own
        # session, PDEATHSIG), and then: "children" does nothing more, "ignore" ignores TERM, "stop" stops itself,
        # "note" does not stop at TERM either, and writes when it came (run-term, seconds since the boot).
        import signal
        mode = hard.read_text().strip()
        if mode == 'ignore':
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if mode == 'note':
            def note(number, frame):
                with open(Path(os.environ['FAKE_DIR']) / 'run-term', 'a') as came:
                    came.write('%.2f\n' % time.clock_gettime(time.CLOCK_BOOTTIME))
            signal.signal(signal.SIGTERM, note)
        if REAL_KIT not in sys.path:
            sys.path.insert(0, REAL_KIT)
        import office_dolt
        logs = Path(sys.argv[sys.argv.index('--logs') + 1])
        loop = ('import os, sys, time\nfor _ in range(480):\n    if not os.path.isdir(sys.argv[1]):\n        break\n'
                '    time.sleep(0.25)\n')
        kids = [office_dolt.spawn_process([sys.executable, '-c', loop, os.environ['FAKE_DIR'], name], run_root,
                                          logs / (name + '.log'), dict(os.environ)) for name in ('fake-db', 'fake-web')]
        with open(Path(os.environ['FAKE_DIR']) / 'run-children', 'a') as pids:
            pids.write('%s\n' % ' '.join(str(kid.pid) for kid in kids))
        (logs / 'hard-ready').write_text('')
        if mode == 'stop':
            os.kill(os.getpid(), signal.SIGSTOP)
    # Up to 120 s, and not past the end of the test rig (a process of a finished test does not linger).
    for _ in range(480):
        if not Path(os.environ['FAKE_DIR']).is_dir():
            break
        time.sleep(0.25)
if Path(sys.argv[0]).name == 'office_verify.py':
    swap = Path(os.environ['FAKE_DIR']) / 'swap-scratch-at-verify'
    if swap.is_file():
        # The drill's scratch folder is swapped for a symbolic link after its check passed (O4).
        scratch = Path(sys.argv[sys.argv.index('--root') + 1]).parent
        os.rename(str(scratch), str(scratch) + '.moved')
        os.symlink(swap.read_text().strip(), str(scratch))
        swap.unlink()
    print('{"fixture": "verify"}')
    sys.exit(1 if (Path(os.environ['FAKE_DIR']) / 'verify-fail').is_file() else 0)
if sys.argv[1:2] == ['prepare']:
    root = Path(sys.argv[sys.argv.index('--root') + 1])
    fake = Path(os.environ['FAKE_DIR'])
    mark = root / 'prepare.unfinished'
    # kittrial-rzpl: as office_service.py prepare does. A finished runtime (no mark) is only checked; an unfinished
    # one is done again, its settings kept; the mark is the first file and goes last.
    if (root / 'deployment.private.json').is_file() and not mark.exists():
        sys.exit(0)
    root.mkdir(parents=True, exist_ok=True)
    mark.write_text('')
    if (fake / 'prepare-fail').exists():
        (fake / 'prepare-fail').unlink()
        sys.exit('office-service: %s/bin/bd cannot start: version GLIBC_2.34 not found (fixture)' % root)
    for name in ('data', 'projects', 'backups'):
        (root / name).mkdir(exist_ok=True)
    if not (root / 'deployment.private.json').is_file():
        (root / 'deployment.private.json').write_text('{"unit": "office-foreground", "fixture": true}')
    # As office_service.py prepare does: absolute paths of THIS root.
    (root / 'server.json').write_text(json.dumps({'listener': {'socket': str(root / 'mysql.sock')},
                                                  'data_dir': str(root / 'data'),
                                                  'cfg_dir': str(root / 'data' / '.doltcfg')}))
    (root / 'bin').mkdir(exist_ok=True)
    (root / 'bin' / 'bd').write_text('#!/bin/sh\nexit 0\n')
    (root / 'bin' / 'bd').chmod(0o755)
    if not (fake / 'prepare-leaves-mark').exists():
        mark.unlink()
'''.replace('@REAL_KIT@', repr(str(KIT)))

# ssh [options] HOST COMMAND: runs COMMAND with sh in FAKE_SSH_HOSTS/HOST (HOME there too), stdin passed
# through. A host with no folder is unreachable (exit 255, as ssh does).
FAKE_SSH = r'''#!/bin/sh
# Every argument, delimited, for the r2 checks of `--` (kittrial-kmzx r2, KMZX-03).
for a in "$@"; do printf '<%s>' "$a"; done >> "$FAKE_DIR/ssh-argv.log"; echo >> "$FAKE_DIR/ssh-argv.log"
while [ $# -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    -o|-i|-p|-l|-F) shift 2 ;;
    -oProxyCommand=*) sh -c "${1#-oProxyCommand=}" < /dev/null; shift ;;   # as real ssh runs it, locally
    -*) shift ;;
    *) break ;;
  esac
done
host=$1; shift
echo "ssh $host $*" >> "$FAKE_DIR/calls.log"
# kittrial-kmzx r3 item 1: with the FIFO $FAKE_DIR/ssh-hold there, the next role query says it is held and waits.
case "$*" in *" role")
  if [ -p "$FAKE_DIR/ssh-hold" ]; then
    mv "$FAKE_DIR/ssh-hold" "$FAKE_DIR/ssh-hold.$$" 2>/dev/null && { : > "$FAKE_DIR/ssh-held"; cat "$FAKE_DIR/ssh-hold.$$" > /dev/null; rm -f "$FAKE_DIR/ssh-hold.$$"; }
  fi ;;
esac
dir=$FAKE_SSH_HOSTS/$host
[ -d "$dir" ] || { echo "ssh: connect to host $host port 22: No route to host" >&2; exit 255; }
cd "$dir" && HOME=$dir/home exec sh -c "$*"
'''

FAKE_SYSTEMCTL = r'''#!/bin/sh
# A user systemd: the unit files on disk, and the copy systemd LOADED at the last daemon-reload (kittrial-kmzx r2,
# T1: start runs the loaded unit's ExecStartPre, as systemd does). Per-machine switches under $HOME.
echo "systemctl $*" >> "$FAKE_DIR/calls.log"
[ "$1" = --user ] && shift
state=$HOME/.fake-systemd-active
units=$HOME/.config/systemd/user
loaded=$HOME/.fake-systemd-loaded
enabled=$HOME/.fake-systemd-enabled
mainpid=$HOME/.fake-systemd-mainpid
# kittrial-kmzx r3 item 5: what systemd loads is the unit file and then its drop-ins (UNIT.d/*.conf), in order.
merged() { cat "$units/$1"; for d in "$units/$1.d"/*.conf; do [ -f "$d" ] && cat "$d"; done; }
# The effective entries of an Exec property in the loaded unit: an empty assignment resets the list (systemd).
entries() { [ -f "$loaded/$2" ] && awk -v k="$1" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2); if (v == "") n = 0; else e[++n] = v } END { for (i = 1; i <= n; i++) print e[i] }' "$loaded/$2"; }
case "$1" in
  is-active)
    [ -f "$HOME/.fake-systemd-unknown" ] && exit 4
    # r3, after the mutant run: is-active-seq scripts the next answers, one line each (then the state as usual).
    if [ -s "$FAKE_DIR/is-active-seq" ]; then
      next=$(sed -n 1p "$FAKE_DIR/is-active-seq"); tail -n +2 "$FAKE_DIR/is-active-seq" > "$FAKE_DIR/is-active-seq.t"
      mv "$FAKE_DIR/is-active-seq.t" "$FAKE_DIR/is-active-seq"
      [ "$2" = --quiet ] || echo "$next"; [ "$next" = active ] && exit 0; exit 3
    fi
    if [ -f "$state" ]; then [ "$2" = --quiet ] || echo active; exit 0; fi
    [ "$2" = --quiet ] || echo inactive; exit 3 ;;
  daemon-reload)
    [ -f "$HOME/.fake-systemd-reload-fail" ] && exit 1
    [ -f "$HOME/.fake-systemd-reload-stale" ] && exit 0    # says it reloaded, loads nothing new
    mkdir -p "$loaded"
    for f in "$loaded"/*; do [ -f "$f" ] && rm -f "${f:?}"; done
    [ -d "$units" ] && for f in "$units"/*; do [ -f "$f" ] && merged "${f##*/}" > "$loaded/${f##*/}"; done
    exit 0 ;;
  show)
    # show -p PROPERTY --value UNIT
    case "$3" in
      ExecStartPre|ExecStart)
        # As systemd 239 (RHEL 8) prints it: one entry per line, argv words joined by a space, a leading - as
        # ignore_errors=yes (kittrial-kmzx r3 item 5).
        entries "$3" "$5" | sed 's/%%/%/g' | tr -d '"' | while IFS= read -r e; do
          ig=no; case "$e" in -*) ig=yes; e=${e#-} ;; esac
          printf '{ path=%s ; argv[]=%s ; ignore_errors=%s ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }\n' "${e%% *}" "$e" "$ig"
        done ;;
      NeedDaemonReload) if [ -f "$units/$5" ] && ! merged "$5" | cmp -s - "$loaded/$5"; then echo yes; else echo no; fi ;;
      MainPID) mp=$(cat "$mainpid" 2>/dev/null); if [ -f "$state" ] && [ -n "$mp" ] && kill -0 "$mp" 2>/dev/null; then echo "$mp"; else echo 0; fi ;;
    esac
    exit 0 ;;
  start)
    [ -f "$FAKE_DIR/start-fail-before-pre" ] && exit 1    # r3: systemd refuses before any ExecStartPre runs
    # kittrial-kmzx r4 A-R3-02/03: with the FIFO $FAKE_DIR/start-hold there, this start says it is held and waits
    # before its ExecStartPre (the orc.sh start that asked holds orc.lock, and its gate.admit is written).
    if [ -p "$FAKE_DIR/start-hold" ]; then
      mv "$FAKE_DIR/start-hold" "$FAKE_DIR/start-hold.$$" 2>/dev/null && { : > "$FAKE_DIR/start-held"; cat "$FAKE_DIR/start-hold.$$" > /dev/null; rm -f "$FAKE_DIR/start-hold.$$"; }
    fi
    unit=$units/$2; [ -f "$loaded/$2" ] && unit=$loaded/$2
    if [ -f "$unit" ]; then
      # Run as systemd runs them: the effective entries, a fresh environment, no descriptor of the caller's
      # (kittrial-kmzx r3 item 1: an ExecStartPre never inherits the lock of the orc.sh start that asked).
      if [ -f "$loaded/$2" ]; then entries ExecStartPre "$2"; else grep '^ExecStartPre=' "$unit" | sed 's/^ExecStartPre=//'; fi | sed 's/%%/%/g' > "$HOME/.fake-pre"
      while IFS= read -r pre; do
        ig=no; case "$pre" in -*) ig=yes; pre=${pre#-} ;; esac
        env -i HOME="$HOME" PATH="$PATH" LANG=C FAKE_DIR="$FAKE_DIR" FAKE_SSH_HOSTS="$FAKE_SSH_HOSTS" TMPDIR="$TMPDIR" \
          TZ="$TZ" INVOCATION_ID=fake sh -c "$pre" < /dev/null 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&- || [ $ig = yes ] || exit 1
      done < "$HOME/.fake-pre"
    fi
    [ -f "$FAKE_DIR/start-fail" ] && exit 1
    if [ -f "$FAKE_DIR/start-fail-unknown" ]; then : > "$HOME/.fake-systemd-unknown"; exit 1; fi
    if [ -f "$FAKE_DIR/start-replaces" ]; then
      r=$(cat "$FAKE_DIR/start-replaces"); rm -f "$FAKE_DIR/start-replaces"
      mv "$r" "$r.replaced-at-start" && mkdir "$r"
    fi
    # kittrial-kmzx r3 items 4/5: the service command really runs (the effective ExecStart), and its pid is MainPID.
    if [ -f "$loaded/$2" ]; then
      cmd=$(entries ExecStart "$2" | tail -n 1 | sed 's/%%/%/g')
      if [ -n "$cmd" ]; then
        if [ -f "$FAKE_DIR/start-serves-other-root" ]; then
          # The process that runs serves another runtime than the one its unit names (item 5).
          other=$(cat "$FAKE_DIR/start-serves-other-root"); rm -f "$FAKE_DIR/start-serves-other-root"
          cmd=$(printf '%s\n' "$cmd" | sed "s|--root [^ ]*|--root $other|")
        fi
        env -i HOME="$HOME" PATH="$PATH" LANG=C FAKE_DIR="$FAKE_DIR" TMPDIR="$TMPDIR" TZ="$TZ" \
          sh -c "exec $cmd" < /dev/null > /dev/null 2>&1 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&- &
        echo $! > "$mainpid"
      fi
    fi
    : > "$state" ;;
  stop)
    [ -f "$HOME/.fake-systemd-stop-fail" ] && exit 1
    mp=$(cat "$mainpid" 2>/dev/null)
    if [ -n "$mp" ]; then
      kill -TERM "$mp" 2>/dev/null; i=0
      while kill -0 "$mp" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
      rm -f "$mainpid"
    fi
    rm -f "${state:?}" ;;
  enable|disable)
    what=$1; shift; [ "$1" = --now ] && shift
    unit=${1:?}
    # kittrial-kmzx r3 item 3: a systemd that refuses to enable anything.
    [ "$what" = enable ] && [ -f "$HOME/.fake-systemd-enable-fail" ] && exit 1
    [ "$what" = disable ] && [ -f "$HOME/.fake-systemd-disable-fail" ] && exit 1
    mkdir -p "$enabled"
    if [ "$what" = enable ]; then : > "$enabled/$unit"; else rm -f "${enabled:?}/$unit"; fi ;;
  is-enabled) [ -f "$enabled/$2" ] && { echo enabled; exit 0; }; echo disabled; exit 1 ;;
  *) exit 0 ;;
esac
'''

FAKE_LOGINCTL = '#!/bin/sh\necho Linger=yes\n'


def write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Machine:
    """One fake machine: HERE (orc.sh + orc.conf), a HOME, and BASE with a fake install tree."""

    def __init__(self, top, name, rig):
        self.rig = rig
        self.handover = None      # the HANDOVER line of its orc.conf; None: no such line (Rig.open_handover)
        self.dir = top / name
        self.home = self.dir / 'home'
        self.here = self.home / 'orc'
        self.base = self.home / 'orchestra-office'
        self.here.mkdir(parents=True)
        shutil.copy2(str(ORC), str(self.here / 'orc.sh'))
        kit = self.base / 'install' / 'current' / 'kit'
        # kittrial-kmzx r4 A-R3-04: with FAKE_DIR/slow-exec, the service's exec waits that many seconds first (a slow
        # child: its pid runs no office service yet and holds no runtime lock). kittrial-kmzx r4c: only the service
        # itself is slow, never a warm-up or the drill's; slow-exec-started holds the child's pid and what service.pid
        # said at that moment; the wait is many short sleeps, so a child that is ended leaves no long one behind, and
        # it ends early when a test removes slow-exec (SlowChild.release).
        write_exec(self.base / 'install' / 'current' / 'python-runtime' / 'python' / 'bin' / 'python3.12',
                   '#!/bin/sh\nif [ -n "$FAKE_DIR" ] && [ -f "$FAKE_DIR/slow-exec" ] && [ "${1##*/}" = office_service.py ] '
                   '&& [ "$2" = run ]; then case "$*" in *runtime.next.json*|*drill.json*) ;; *)\n'
                   '  echo "$$ $(cat "$HOME/orchestra-office/service.pid" 2>/dev/null)" > "$FAKE_DIR/slow-exec-started.t"\n'
                   '  mv "$FAKE_DIR/slow-exec-started.t" "$FAKE_DIR/slow-exec-started"\n'
                   '  n=$(($(cat "$FAKE_DIR/slow-exec") * 10)); while [ $n -gt 0 ] && [ -f "$FAKE_DIR/slow-exec" ]; do sleep 0.1; n=$((n-1)); done ;; esac; fi\n'
                   'exec %s "$@"\n' % sys.executable)
        write_exec(kit / 'admin.py', FAKE_ADMIN)
        write_exec(kit / 'office_service.py', FAKE_SERVICE)
        write_exec(kit / 'tools' / 'office_verify.py', FAKE_SERVICE)
        (self.base / 'runtime').mkdir(parents=True)
        (self.base / 'logs').mkdir(parents=True)
        # kittrial-kmzx r4 A-R3-02: BASE as setup makes it (umask 077), whatever the umask of the test run.
        os.chmod(str(self.base), 0o700)
        (self.base / 'office.json').write_text('{}')

    def conf(self, **extra):
        lines = ['BASE=%s' % self.base, 'PORT=7443', 'DBPORT=13307', 'GITDIR=', 'MODE=tunnel',
                 'ADDRESS=localhost', 'OWN_PARTY_RULE=off']
        if self.handover:
            lines.append('HANDOVER=%s' % self.handover)
        lines += ['%s=%s' % item for item in extra.items()]
        (self.here / 'orc.conf').write_text('\n'.join(lines) + '\n')

    def role(self, line):
        (self.base / 'role').write_text(line + '\n')

    def role_now(self):
        path = self.base / 'role'
        return path.read_text().split()[:2] if path.is_file() else None

    def is_running(self):
        return (self.home / '.fake-systemd-active').is_file()

    def service_running(self):
        unit = self.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text('[Service]\n')
        (self.home / '.fake-systemd-active').write_text('')

    def env(self):
        return {'PATH': '%s:/usr/bin:/bin' % self.rig.bin, 'HOME': str(self.home), 'LANG': 'C',
                'FAKE_DIR': str(self.rig.fake), 'FAKE_SSH_HOSTS': str(self.rig.hosts),
                'TMPDIR': str(self.rig.tmp), 'TZ': 'America/Toronto'}

    def run(self, *args, stdin=None):
        return subprocess.run([SH, str(self.here / 'orc.sh')] + list(args), cwd=str(self.here), env=self.env(),
                              input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)

    def typed(self, command):
        """``command`` as a person types it in the folder of orc.sh."""
        return subprocess.run([SH, '-c', command], cwd=str(self.here), env=self.env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)


class Rig:
    def __init__(self):
        self.top = Path(tempfile.mkdtemp(prefix='orc-sh-test-'))
        self.bin = self.top / 'bin'
        self.fake = self.top / 'fake'
        self.hosts = self.top / 'hosts'
        self.tmp = self.top / 'tmp'
        for d in (self.bin, self.fake, self.hosts, self.tmp):
            d.mkdir()
        write_exec(self.bin / 'ssh', FAKE_SSH)
        write_exec(self.bin / 'systemctl', FAKE_SYSTEMCTL)
        write_exec(self.bin / 'loginctl', FAKE_LOGINCTL)
        write_exec(self.bin / 'id', '#!/bin/sh\nif [ -f "$FAKE_DIR/root" ] && [ "$1" = -u ]; then echo 0; exit 0; fi\n'
                                    'exec /usr/bin/id "$@"\n')
        self.primary = Machine(self.top, 'primary', self)
        # The spare's folder is the fake ssh host "spare".
        self.spare = Machine(self.hosts, 'spare', self)
        os.symlink(str(self.primary.dir), str(self.hosts / 'primary'))

    def same_name(self, supported):
        """Whether the fake kit has restore-new --same-name (kittrial-9oyn)."""
        flag = self.fake / 'same-name'
        if supported:
            flag.write_text('')
        elif flag.exists():
            flag.unlink()

    def open_handover(self):
        """kittrial-f3bu3: HANDOVER=on in both orc.conf, now and whenever a test writes one again."""
        for machine in (self.primary, self.spare):
            machine.handover = 'on'
            conf = machine.here / 'orc.conf'
            if conf.is_file():
                conf.write_text(conf.read_text() + 'HANDOVER=on\n')

    def projects(self, *names, incomplete=(), skip=()):
        (self.fake / 'projects').write_text('\n'.join(names) + '\n')
        (self.fake / 'incomplete').write_text('\n'.join(incomplete) + '\n')
        (self.fake / 'skip').write_text('\n'.join(skip) + '\n')

    def calls(self):
        path = self.fake / 'calls.log'
        return path.read_text().splitlines() if path.is_file() else []

    def close(self):
        shutil.rmtree(str(self.top), ignore_errors=True)


def text(result):
    return result.stdout.decode() + result.stderr.decode()


# ---------------------------------------------------------------------------------------------------
# Slice 1: the default git folder is EMPTY, and no path default ships.
# ---------------------------------------------------------------------------------------------------

CONF_LINE = re.compile(r'^([A-Z_]+)=(.*)$')


def heredoc_defaults(script_text):
    """The KEY=value lines orc.sh writes into a fresh orc.conf (its first heredoc)."""
    start = script_text.index("<<EOF\n") + len("<<EOF\n")
    end = script_text.index("\nEOF\n", start)
    return [CONF_LINE.match(line).groups() for line in script_text[start:end].splitlines() if CONF_LINE.match(line)]


class EmptyGitDefault(unittest.TestCase):
    def test_orc_sh_gitdir_default_is_empty(self):
        defaults = dict(heredoc_defaults(ORC.read_text()))
        self.assertIn('GITDIR', defaults, 'orc.sh must still write a GITDIR line into a fresh orc.conf')
        self.assertEqual(defaults['GITDIR'], '', 'the GITDIR default must be EMPTY')

    def test_no_path_default_in_orc_sh(self):
        # A default may name a place under the user's own $HOME (BASE), never an absolute or ~ path.
        for key, value in heredoc_defaults(ORC.read_text()):
            self.assertFalse(value.startswith(('/', '~', '.')),
                             'orc.sh writes a path default %s=%s; defaults may only be empty or under $HOME'
                             % (key, value))

    def test_no_gitdir_value_anywhere_in_office_install(self):
        # orc.sh, the README and anything else shipped beside them: no GITDIR=<something> anywhere.
        self.assertTrue(README.is_file(), 'office-install/README.md is missing')
        for path in sorted(INSTALL_DIR.rglob('*')) + [ORC]:
            if not path.is_file():
                continue
            for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1):
                found = re.search(r'\bGITDIR=([^\s`"\']+)', line)
                self.assertIsNone(found, '%s:%d gives GITDIR a value: %s' % (path.name, number, line.strip()))

    def test_fresh_setup_writes_an_empty_gitdir(self):
        rig = Rig()
        try:
            conf = rig.primary.here / 'orc.conf'
            self.assertFalse(conf.exists())
            result = rig.primary.run('setup')
            self.assertEqual(result.returncode, 0, text(result))
            lines = conf.read_text().splitlines()
            self.assertIn('GITDIR=', lines)
            for line in lines:
                found = CONF_LINE.match(line)
                if found and found.group(2).startswith('/'):
                    self.assertTrue(found.group(2).startswith(str(rig.primary.home) + '/'),
                                    'fresh orc.conf has a path default outside $HOME: %s' % line)
        finally:
            rig.close()


# ---------------------------------------------------------------------------------------------------
# Slice 2: sh orc.sh ship
# ---------------------------------------------------------------------------------------------------

class ShipRig(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.p = self.rig.primary
        self.s = self.rig.spare
        self.p.conf(SPARE='spare', SPARE_ORC=str(self.s.here / 'orc.sh'))
        self.s.conf()
        self.p.service_running()
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        self.s.role('spare 1 2026-12-22T00:00:00Z')
        self.rig.projects('alpha', 'beta')

    def tearDown(self):
        self.rig.close()

    def copies(self):
        folder = self.s.base / 'copies'
        return sorted(p.name for p in folder.iterdir() if STAMP_RE.match(p.name)) if folder.is_dir() else []

    def ship(self):
        return self.p.run('ship')


class Ship(ShipRig):
    def test_ship_runs_backup_status_copy_then_ssh_in_that_order(self):
        result = self.ship()
        self.assertEqual(result.returncode, 0, text(result))
        steps = []
        for line in self.rig.calls():
            if line.startswith('admin '):
                words = line.split()
                steps.append(words[words.index('--root') + 2])
            elif line.startswith('ssh spare') and ' receive ' in line:
                steps.append('ssh-receive')
        self.assertEqual(steps, ['backup', 'backup-status', 'backup-copy', 'ssh-receive'])
        backup = [line for line in self.rig.calls() if line.startswith('admin ') and ' backup ' in line + ' ']
        self.assertIn('backup --all', backup[0])
        status = [line for line in self.rig.calls() if ' backup-status' in line][0]
        self.assertIn('--require-complete', status)

    def test_spare_holds_a_verified_copy_with_the_web_state_pair(self):
        result = self.ship()
        self.assertEqual(result.returncode, 0, text(result))
        copies = self.copies()
        self.assertEqual(len(copies), 1, text(result))
        copy = self.s.base / 'copies' / copies[0]
        for name in ('alpha', 'beta', 'alpha.coordination.json', 'http-state.json',
                     'http-state.json.records.sqlite3', 'backup-copy-run.json', 'SHA256SUMS'):
            self.assertTrue((copy / name).exists(), name)
        check = subprocess.run(['sha256sum', '-c', '--quiet', 'SHA256SUMS'], cwd=str(copy),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        listed = {line.split(None, 1)[1].lstrip('*') for line in (copy / 'SHA256SUMS').read_text().splitlines()}
        # kittrial-kmzx r2 T2/O11: only the ROOT SHA256SUMS is left out; a nested file of that name is listed.
        on_disk = {'./' + str(p.relative_to(copy)) for p in copy.rglob('*')
                   if p.is_file() and p.relative_to(copy) != Path('SHA256SUMS')}
        self.assertIn('./alpha/SHA256SUMS', on_disk)
        self.assertEqual({x if x.startswith('./') else './' + x for x in listed}, on_disk)
        # Credential-bearing files stay private at rest on the spare.
        self.assertEqual((copy / 'http-state.json').stat().st_mode & 0o077, 0)
        self.assertEqual(copy.stat().st_mode & 0o077, 0)
        # kittrial-kmzx r2 T2/O15: exactly 0700 folders and 0600 files, owned by this user, across the whole tree.
        for path in [copy] + list(copy.rglob('*')):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600, path)
            self.assertEqual(path.stat().st_uid, os.getuid(), path)

    def test_status_line_on_the_spare_names_the_last_copy(self):
        self.assertEqual(self.ship().returncode, 0)
        last = (self.s.base / 'copies' / 'last').read_text().strip()
        self.assertEqual(last, self.copies()[-1])

    def test_refuses_an_incomplete_set_and_names_the_project(self):
        self.rig.projects('alpha', 'beta', incomplete=('beta',))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('beta', result.stderr.decode())
        self.assertIn('NOT SHIPPED', text(result))
        self.assertFalse(any(line.startswith('ssh ') and ' receive ' in line for line in self.rig.calls()), self.rig.calls())
        self.assertFalse(any(' backup-copy ' in line for line in self.rig.calls()), self.rig.calls())
        self.assertEqual(self.copies(), [])

    def test_refuses_when_backup_copy_skips_a_project(self):
        # The status gate passed, then backup-copy skipped a project (changed in between): still refused.
        self.rig.projects('alpha', 'beta', skip=('alpha',))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('alpha', result.stderr.decode())
        self.assertFalse(any(line.startswith('ssh ') and ' receive ' in line for line in self.rig.calls()), self.rig.calls())
        self.assertEqual(self.copies(), [])

    def test_refuses_without_a_spare_named(self):
        self.p.conf()
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SPARE', result.stderr.decode())
        self.assertFalse(any(line.startswith('admin ') for line in self.rig.calls()))

    def test_refuses_when_the_service_is_not_running(self):
        (self.p.home / '.fake-systemd-active').unlink()
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(line.startswith('admin ') for line in self.rig.calls()))

    def test_unreachable_spare_fails_and_says_so(self):
        self.p.conf(SPARE='nowhere', SPARE_ORC=str(self.s.here / 'orc.sh'))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('NOT SHIPPED', text(result))

    def test_keeps_the_last_48_copies(self):
        folder = self.s.base / 'copies'
        folder.mkdir(parents=True)
        old = ['202612%02dT%02d0000Z' % (1 + i // 24, i % 24) for i in range(48)]
        for name in old:
            (folder / name).mkdir()
            (folder / name / 'marker').write_text(name)
        result = self.ship()
        self.assertEqual(result.returncode, 0, text(result))
        copies = self.copies()
        self.assertEqual(len(copies), 48, text(result))
        self.assertNotIn(old[0], copies)
        self.assertEqual(copies[:-1], old[1:])

    def test_prunes_only_copies_by_exact_name_never_by_glob(self):
        folder = self.s.base / 'copies'
        folder.mkdir(parents=True)
        old = ['202612%02dT%02d0000Z' % (1 + i // 24, i % 24) for i in range(48)]
        for name in old:
            (folder / name).mkdir()
        # Things beside the copies that a glob such as 2026* or 202612* would catch: never touched.
        bystanders = ['2026-notes', '20261201T000000Z.keep', '202612-readme.txt', 'incoming-extra']
        for name in bystanders:
            (folder / name).write_text('keep me')
        self.assertEqual(self.ship().returncode, 0)
        for name in bystanders:
            self.assertTrue((folder / name).is_file(), name + ' was deleted')

    def test_no_rm_with_a_glob_in_orc_sh(self):
        for number, line in enumerate(ORC.read_text().splitlines(), 1):
            code = line.split('#', 1)[0]
            if re.search(r'\brm\b', code):
                self.assertNotRegex(code, r'[*?\[]', 'orc.sh:%d deletes with a glob: %s' % (number, line.strip()))

    def test_the_local_staging_copy_is_removed_after_a_good_ship(self):
        self.assertEqual(self.ship().returncode, 0)
        staging = self.p.base / 'ship'
        self.assertEqual([p for p in staging.iterdir()] if staging.is_dir() else [], [])


class Receive(ShipRig):
    """The spare's side alone: sh orc.sh receive STAMP reads a tar of STAMP/ on stdin."""

    def bundle(self, stamp, mutate=None):
        src = self.rig.top / 'send' / stamp
        src.parent.mkdir(parents=True, exist_ok=True)
        # kittrial-kmzx r2 (O10/KMZX-06): receive checks the records, so the copy is a complete one the fake kit
        # made (backup --all, then backup-copy), with its backup status, run record and web-state pair.
        admin = [sys.executable, str(self.p.base / 'install' / 'current' / 'kit' / 'admin.py'),
                 '--root', str(self.p.base / 'runtime')]
        env = dict(os.environ, FAKE_DIR=str(self.rig.fake))
        for cmd in (['backup', '--all'], ['backup-copy', str(src)]):
            subprocess.run(admin + cmd, env=env, check=True, stdout=subprocess.DEVNULL)
        # kittrial-kmzx r3 item 7: ship records the sha256 of each web-state file and of the completeness record
        # (orc-ship.json), and receive checks them; the sender's copy has it, as ship writes it.
        import hashlib
        digest = lambda name: hashlib.sha256((src / name).read_bytes()).hexdigest()
        (src / 'orc-ship.json').write_text(json.dumps({
            'schema_version': 1, 'backup_status_sha256': digest('backup-status.json'),
            'web_state': {name: {'bytes': (src / name).stat().st_size, 'sha256': digest(name)}
                          for name in ('http-state.json', 'http-state.json.records.sqlite3')}}))
        subprocess.run('find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
                       shell=True, cwd=str(src), check=True)
        if mutate:
            mutate(src)
        out = self.rig.top / 'send.tar'
        with tarfile.open(str(out), 'w') as tar:
            tar.add(str(src), arcname=stamp)
        return out.read_bytes()

    def test_a_good_copy_is_kept(self):
        stamp = '20261222T120000Z'
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp))
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.copies(), [stamp])

    def test_a_changed_file_is_refused_and_nothing_is_kept(self):
        stamp = '20261222T120000Z'
        def tamper(src):
            (src / 'alpha' / 'native.bin').write_bytes(b'changed in transit')
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, tamper))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.copies(), [])
        incoming = self.s.base / 'copies' / 'incoming'
        self.assertEqual(list(incoming.iterdir()) if incoming.is_dir() else [], [])

    def test_a_file_not_in_the_checksums_is_refused(self):
        stamp = '20261222T120000Z'
        def extra(src):
            (src / 'unlisted.bin').write_bytes(b'x')
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, extra))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.copies(), [])

    def test_a_partial_copy_run_is_refused(self):
        stamp = '20261222T120000Z'
        def partial(src):
            run = json.loads((src / 'backup-copy-run.json').read_text())
            run['status'] = 'partial'
            (src / 'backup-copy-run.json').write_text(json.dumps(run))
            subprocess.run('find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
                           shell=True, cwd=str(src), check=True)
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, partial))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.copies(), [])

    def test_a_bad_stamp_is_refused(self):
        for stamp in ('../x', '2026*', '', 'copies', '20261222T120000Z/..'):
            result = self.s.run('receive', stamp, stdin=b'')
            self.assertNotEqual(result.returncode, 0, stamp)

    def test_an_existing_copy_is_not_overwritten(self):
        stamp = '20261222T120000Z'
        self.assertEqual(self.s.run('receive', stamp, stdin=self.bundle(stamp)).returncode, 0)
        before = (self.s.base / 'copies' / stamp / 'SHA256SUMS').read_bytes()
        shutil.rmtree(str(self.rig.top / 'send'))
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.s.base / 'copies' / stamp / 'SHA256SUMS').read_bytes(), before)


# ---------------------------------------------------------------------------------------------------
# Slice 4: the role marker and the gate (S0 point 1, fencing)
# ---------------------------------------------------------------------------------------------------

# Whether THIS kit's admin.py has restore-new --same-name (kittrial-9oyn). Until it does, the end-to-end
# take-over test is an expected failure: orc.sh refuses take-over on a kit without it.
KIT_HAS_SAME_NAME = bool(re.search(r"add_argument\(\s*'--same-name'", (KIT / 'admin.py').read_text()))
UNREACHABLE_LINE = 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"'


class TwoMachines(unittest.TestCase):
    """The primary (peer: host "spare") and the spare (peer: host "primary"), each with a role."""

    def setUp(self):
        self.rig = Rig()
        self.p, self.s = self.rig.primary, self.rig.spare
        self.p.conf(PEER='spare', PEER_ORC=str(self.s.here / 'orc.sh'))
        self.s.conf(PEER='primary', PEER_ORC=str(self.p.here / 'orc.sh'))
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        self.s.role('spare 1 2026-12-22T00:00:00Z')
        self.rig.projects('alpha', 'beta')

    def tearDown(self):
        self.rig.close()

    def unreachable(self, machine):
        """Cut the fake network to one machine (the ssh host folder goes away)."""
        os.unlink(str(self.rig.hosts / 'primary')) if machine is self.p else \
            os.rename(str(self.rig.hosts / 'spare'), str(self.rig.top / 'spare-cut'))

    def service_on(self, machine):
        unit = machine.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        if unit.is_file() and 'ExecStartPre' not in unit.read_text():
            unit.unlink()          # the bare fixture unit from service_running(); a real service on replaces it
        result = machine.run('service', 'on')
        self.assertEqual(result.returncode, 0, text(result))
        return machine.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'

    def boot(self, machine):
        """What systemd does at boot with linger: start the unit, without orc.sh start."""
        env = {'PATH': '%s:/usr/bin:/bin' % self.rig.bin, 'HOME': str(machine.home), 'FAKE_DIR': str(self.rig.fake),
               'FAKE_SSH_HOSTS': str(self.rig.hosts), 'TMPDIR': str(self.rig.tmp)}
        return subprocess.run(['systemctl', '--user', 'start', 'orchestra-office.service'], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class Gate(TwoMachines):
    def test_service_on_puts_the_gate_in_front_of_every_start(self):
        unit = self.service_on(self.s)
        pre = [line for line in unit.read_text().splitlines() if line.startswith('ExecStartPre=')]
        self.assertEqual(len(pre), 1, unit.read_text())
        self.assertRegex(pre[0], r'orc\.sh gate$')

    def test_a_spare_refuses_start(self):
        result = self.s.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('take-over', result.stderr.decode())
        self.assertFalse(self.s.is_running())

    def test_a_spare_does_not_start_at_boot(self):
        self.service_on(self.s)
        self.boot(self.s)
        self.assertFalse(self.s.is_running(), 'systemd started a spare without the gate')

    def test_a_fenced_old_primary_does_not_start_at_boot(self):
        self.service_on(self.p)
        self.p.role('fenced 2 2026-12-22T00:00:00Z')
        self.boot(self.p)
        self.assertFalse(self.p.is_running())

    def test_a_primary_starts_when_the_spare_answers_stopped(self):
        self.service_on(self.p)
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.p.is_running())

    def test_an_unreachable_spare_refuses_the_primary_start_and_says_what_to_type(self):
        self.service_on(self.p)
        self.unreachable(self.s)
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.p.is_running())
        self.assertEqual((self.p.base / 'status.line').read_text().strip(), UNREACHABLE_LINE)
        status = self.p.run('status')
        self.assertIn(UNREACHABLE_LINE, text(status))
        self.boot(self.p)
        self.assertFalse(self.p.is_running(), 'an unreachable spare was taken as stopped at boot')

    def test_the_typed_override_starts_it_and_is_logged(self):
        self.service_on(self.p)
        self.unreachable(self.s)
        result = self.p.run('start', '--spare-is-stopped', 'spare powered off for disk work')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.p.is_running())
        self.assertIn('spare powered off for disk work', (self.p.base / 'logs' / 'role.log').read_text())
        self.assertFalse((self.p.base / 'status.line').exists())

    def test_the_override_needs_a_reason(self):
        self.unreachable(self.s)
        result = self.p.run('start', '--spare-is-stopped', '')
        self.assertNotEqual(result.returncode, 0)

    def test_a_primary_fences_itself_when_the_peer_is_primary_at_a_newer_epoch(self):
        self.service_on(self.p)
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        self.boot(self.p)
        self.assertFalse(self.p.is_running())
        self.assertEqual(self.p.role_now(), ['fenced', '2'])

    def test_an_older_epoch_peer_does_not_fence_this_primary_but_still_refuses(self):
        self.p.role('primary 3 2026-12-22T00:00:00Z')
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.p.role_now(), ['primary', '3'])

    def test_no_role_refuses(self):
        (self.p.base / 'role').unlink()
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('role', result.stderr.decode())

    def test_role_is_set_once_by_hand(self):
        (self.p.base / 'role').unlink()
        self.assertEqual(self.p.run('role', 'primary').returncode, 0)
        self.assertEqual(self.p.role_now(), ['primary', '1'])
        self.assertNotEqual(self.p.run('role', 'spare').returncode, 0)
        self.assertEqual(self.p.role_now(), ['primary', '1'])

    def test_role_query_answers_one_line(self):
        out = self.s.run('role').stdout.decode().strip().splitlines()
        self.assertEqual(out[-1], 'role=spare epoch=1 service=stopped')

    def test_ship_fences_a_running_old_primary_when_the_peer_is_primary(self):
        self.p.service_running()
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        result = self.p.run('ship')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('NOT SHIPPED', text(result))
        self.assertFalse(self.p.is_running(), 'the old primary kept running')
        self.assertEqual(self.p.role_now(), ['fenced', '2'])
        self.assertFalse(any(line.startswith('admin ') for line in self.rig.calls()), self.rig.calls())

    def test_receive_refuses_while_this_machine_is_primary(self):
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        result = self.s.run('receive', '20261222T120000Z', stdin=b'')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('primary', result.stderr.decode())
        self.assertFalse((self.s.base / 'copies' / 'incoming' / '20261222T120000Z.partial').exists())

    def test_ship_refuses_on_a_machine_that_is_not_primary(self):
        self.s.service_running()
        result = self.s.run('ship')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(line.startswith('admin ') for line in self.rig.calls()))

    def test_the_spare_status_line(self):
        self.p.service_running()
        self.assertEqual(self.p.run('ship').returncode, 0)
        stamp = (self.s.base / 'copies' / 'last').read_text().strip()
        lines = self.s.run('status').stdout.decode().splitlines()
        import datetime, zoneinfo
        moment = datetime.datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=datetime.timezone.utc)
        local = moment.astimezone(zoneinfo.ZoneInfo('America/Toronto')).strftime('%H:%M')
        self.assertEqual(lines[0], 'spare: last copy %s, stopped' % local)


# ---------------------------------------------------------------------------------------------------
# Slice 3: sh orc.sh take-over (on the spare)
# ---------------------------------------------------------------------------------------------------

class TakeOver(TwoMachines):
    def setUp(self):
        super().setUp()
        self.rig.open_handover()
        self.rig.same_name(True)
        self.p.service_running()
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        (self.p.home / '.fake-systemd-active').unlink()      # the primary goes down
        self.service_on(self.s)
        self.original_runtime = sorted(p.name for p in (self.s.base / 'runtime').iterdir())

    def restores(self):
        return [line for line in self.rig.calls() if ' restore-new ' in line and '--help' not in line]

    def assert_left_as_spare(self, epoch='1'):
        # kittrial-kmzx r3 item 2: once the take-over has tried to fence the other machine at the new epoch, a
        # rollback keeps that epoch (the epoch never goes down).
        self.assertEqual(self.s.role_now(), ['spare', epoch])
        self.assertFalse(self.s.is_running())
        self.assertEqual(sorted(p.name for p in (self.s.base / 'runtime').iterdir()), self.original_runtime)
        self.assertFalse((self.s.base / 'runtime.next').exists())

    def take_over_works(self, *args):
        result = self.s.run('take-over', *args)
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.s.role_now(), ['primary', '2'])
        self.assertTrue(self.s.is_running())
        for name in ('alpha', 'beta'):
            self.assertTrue((self.s.base / 'runtime' / 'projects' / name / 'restored-from').is_file(), name)
        kept = [p.name for p in self.s.base.iterdir() if p.name.startswith('runtime.spare-')]
        self.assertEqual(len(kept), 1, 'the spare\'s old runtime must be kept, renamed')
        restores = self.restores()
        self.assertEqual(len(restores), 2, restores)
        for line in restores:
            self.assertIn('--same-name', line)
        self.assertNotIn('--restore-http-state', restores[0])
        self.assertIn('--restore-http-state', restores[-1])
        self.assertIn('came back enabled', result.stdout.decode())
        return result, restores

    def test_take_over_end_to_end_on_this_kit(self):
        """The fake kit answers --same-name exactly as THIS kit's admin.py does. This kit has it since the merge of
        kittrial-9oyn, so this is a plain test (it was an expected failure before that merge)."""
        self.assertTrue(KIT_HAS_SAME_NAME, "this kit's admin.py has no restore-new --same-name (kittrial-9oyn)")
        self.rig.same_name(KIT_HAS_SAME_NAME)
        self.take_over_works()

    def test_take_over_with_the_primary_answering_stopped(self):
        _, restores = self.take_over_works()
        self.assertIn('--credentials keep', restores[-1])
        self.assertEqual(self.p.role_now(), ['fenced', '2'], 'take-over did not fence the old primary')

    def test_revoke_credentials_is_a_typed_flag(self):
        _, restores = self.take_over_works('--revoke-credentials')
        self.assertIn('--credentials revoke', restores[-1])

    def test_the_old_primary_then_refuses_to_start(self):
        self.take_over_works()
        self.service_on(self.p)
        self.boot(self.p)
        self.assertFalse(self.p.is_running())

    def test_refused_while_the_primary_answers_running(self):
        self.p.service_running()
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.restores(), [])
        self.assert_left_as_spare()

    def test_unreachable_alone_is_not_enough(self):
        self.unreachable(self.p)
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--primary-is-off', result.stderr.decode())
        self.assertEqual(self.restores(), [])
        self.assert_left_as_spare()

    def test_unreachable_with_the_typed_confirmation_takes_over_and_logs_it(self):
        self.unreachable(self.p)
        self.take_over_works('--primary-is-off', 'desktop dead, power supply')
        log = (self.s.base / 'logs' / 'role.log').read_text()
        self.assertIn('desktop dead, power supply', log)

    def test_the_confirmation_needs_a_reason(self):
        self.unreachable(self.p)
        result = self.s.run('take-over', '--primary-is-off', '')
        self.assertNotEqual(result.returncode, 0)
        self.assert_left_as_spare()

    def test_a_failed_restore_leaves_the_spare_as_spare_and_stopped(self):
        (self.rig.fake / 'restore-fail').write_text('beta\n')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('beta', text(result))
        self.assert_left_as_spare()
        self.assertEqual(len([p for p in self.s.base.iterdir() if p.name.startswith('runtime.next.failed-')]), 1)

    def test_project_2_of_3_fails_so_no_switch_and_no_web_state(self):
        # kittrial-9oyn answer, point 2: take-over stops at the first failed project, never switches the runtime
        # and never restores web state into a partial runtime.
        self.rig.projects('alpha', 'beta', 'gamma')
        self.p.service_running()
        import time
        time.sleep(1.1)            # a copy is named by its UTC second; the setUp ship took one already
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        (self.p.home / '.fake-systemd-active').unlink()
        (self.rig.fake / 'restore-fail').write_text('beta\n')
        before = len(self.restores())
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        tried = self.restores()[before:]
        self.assertEqual([line.split(' restore-new ')[1].split()[0] for line in tried], ['alpha', 'beta'], tried)
        self.assertFalse(any('--restore-http-state' in line for line in tried), tried)
        self.assert_left_as_spare()

    def test_the_fresh_runtime_is_started_once_before_the_first_restore(self):
        # A freshly prepared office runtime refuses restore-new until its service has run once
        # (admin.py temporary_office_dolt: "Start the office service once, stop it").
        self.take_over_works()
        calls = self.rig.calls()
        first_restore = next(i for i, line in enumerate(calls) if ' restore-new ' in line and '--help' not in line)
        warm = [i for i, line in enumerate(calls) if line.startswith('office_service run ') and 'runtime.next' in line]
        self.assertTrue(warm and warm[0] < first_restore, calls)

    def test_a_failed_start_leaves_the_spare_as_spare_and_stopped(self):
        (self.rig.fake / 'start-fail').write_text('')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assert_left_as_spare(epoch='2')

    def test_a_second_take_over_is_refused(self):
        self.take_over_works()
        calls = len(self.restores())
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.restores()), calls)
        self.assertEqual(self.s.role_now(), ['primary', '2'])

    def test_a_second_take_over_is_refused_even_with_the_service_stopped(self):
        self.take_over_works()
        self.assertEqual(self.s.run('stop').returncode, 0)
        calls = len(self.restores())
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('second take-over', result.stderr.decode())
        self.assertEqual(len(self.restores()), calls)
        self.assertEqual(self.s.role_now(), ['primary', '2'])

    def test_a_kit_without_same_name_is_refused_before_anything(self):
        self.rig.same_name(False)
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('kittrial-9oyn', result.stderr.decode())
        self.assertEqual(self.restores(), [])
        self.assert_left_as_spare()

    def test_a_damaged_newest_copy_is_passed_over_for_the_newest_good_one(self):
        copies = self.s.base / 'copies'
        good = (copies / 'last').read_text().strip()
        bad = '20991231T235959Z'
        shutil.copytree(str(copies / good), str(copies / bad))
        (copies / bad / 'alpha' / 'native.bin').write_bytes(b'damaged')
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn(good, result.stdout.decode())
        self.assertIn(bad, text(result))
        # kittrial-kmzx r2 KMZX-04: the exact sentences, so a same-second stamp elsewhere in the output cannot pass.
        self.assertIn('using copy %s' % good, result.stdout.decode())
        self.assertIn('copy %s does not check out' % bad, text(result))
        self.assertNotIn('using copy %s' % bad, text(result))

    def test_no_copy_refuses(self):
        copies = self.s.base / 'copies'
        stamp = (copies / 'last').read_text().strip()
        shutil.rmtree(str(copies / stamp))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assert_left_as_spare()

    def test_fail_back_reverse_ship_then_take_over_on_the_old_primary(self):
        self.take_over_works()
        # The acting primary ships back to the fenced old primary, is stopped, and the old primary takes over.
        result = self.s.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.s.run('stop').returncode, 0)
        self.service_on(self.p)
        result = self.p.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.p.role_now(), ['primary', '3'])
        self.assertEqual(self.s.role_now(), ['fenced', '3'])
        self.assertTrue(self.p.is_running())
        kept = [p.name for p in self.p.base.iterdir() if p.name.startswith('runtime.spare-')]
        self.assertEqual(len(kept), 1, 'the old primary\'s runtime is set aside, never merged or deleted')


# ---------------------------------------------------------------------------------------------------
# Slice 5: the user timer for ship (primary) and for the drill (spare)
# ---------------------------------------------------------------------------------------------------

SHIP_CALENDAR = ['OnCalendar=*-*-* 07..19:00:00 America/Toronto', 'OnCalendar=*-*-* 19:30:00 America/Toronto']
DRILL_CALENDAR = ['OnCalendar=Sun *-*-* 03:00:00 America/Toronto']


class Timer(TwoMachines):
    def unit(self, machine, name):
        return machine.home / '.config' / 'systemd' / 'user' / name

    def test_ship_timer_on_the_primary(self):
        (self.rig.fake / 'operators').write_text('coord\n')
        result = self.p.run('timer', 'on')
        self.assertEqual(result.returncode, 0, text(result))
        timer = self.unit(self.p, 'orchestra-office-ship.timer').read_text().splitlines()
        self.assertEqual([line for line in timer if line.startswith('OnCalendar=')], SHIP_CALENDAR)
        service = self.unit(self.p, 'orchestra-office-ship.service').read_text().splitlines()
        self.assertIn('Type=oneshot', service)
        self.assertTrue(any(re.fullmatch(r'ExecStart=/bin/sh \S+/orc\.sh ship', line) for line in service), service)
        calls = self.rig.calls()
        self.assertIn('systemctl --user enable --now orchestra-office-ship.timer', calls)
        self.assertTrue(any(' backup-schedule --note ' in line for line in calls), calls)

    def test_every_systemctl_call_is_a_user_call(self):
        self.p.run('timer', 'on')
        self.s.run('timer', 'on')
        # kittrial-kmzx r2 T2: the check below proves nothing unless systemctl was called.
        self.assertTrue(any(line.startswith('systemctl ') for line in self.rig.calls()), self.rig.calls())
        for line in self.rig.calls():
            if line.startswith('systemctl '):
                self.assertTrue(line.startswith('systemctl --user '), line)

    @unittest.skipUnless(shutil.which('systemd-analyze'), 'no systemd-analyze here')
    def test_the_calendar_lines_are_valid_for_systemd(self):
        for line in SHIP_CALENDAR + DRILL_CALENDAR:
            done = subprocess.run(['systemd-analyze', 'calendar', line.split('=', 1)[1]],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertEqual(done.returncode, 0, done.stdout)

    def test_drill_timer_on_the_spare(self):
        result = self.s.run('timer', 'on')
        self.assertEqual(result.returncode, 0, text(result))
        timer = self.unit(self.s, 'orchestra-office-drill.timer').read_text().splitlines()
        self.assertEqual([line for line in timer if line.startswith('OnCalendar=')], DRILL_CALENDAR)
        service = self.unit(self.s, 'orchestra-office-drill.service').read_text().splitlines()
        self.assertTrue(any(re.fullmatch(r'ExecStart=/bin/sh \S+/orc\.sh drill', line) for line in service), service)
        self.assertFalse(self.unit(self.s, 'orchestra-office-ship.timer').exists())

    def test_never_as_root(self):
        (self.rig.fake / 'root').write_text('')
        result = self.p.run('timer', 'on')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('root', result.stderr.decode())
        self.assertFalse(self.unit(self.p, 'orchestra-office-ship.timer').exists())

    def test_timer_off_keeps_the_files_renamed(self):
        self.assertEqual(self.p.run('timer', 'on').returncode, 0)
        result = self.p.run('timer', 'off')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse(self.unit(self.p, 'orchestra-office-ship.timer').exists())
        self.assertTrue(self.unit(self.p, 'orchestra-office-ship.timer.off').exists())
        self.assertIn('systemctl --user disable --now orchestra-office-ship.timer', self.rig.calls())


# ---------------------------------------------------------------------------------------------------
# Slice 6: the weekly restore drill on the spare
# ---------------------------------------------------------------------------------------------------

class Drill(TwoMachines):
    def setUp(self):
        super().setUp()
        self.p.service_running()
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        self.stamp = (self.s.base / 'copies' / 'last').read_text().strip()

    def scratch(self):
        folder = self.s.base / 'drill-scratch'
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def test_a_good_drill(self):
        self.rig.same_name(True)
        result = self.s.run('drill')
        self.assertEqual(result.returncode, 0, text(result))
        line = (self.s.base / 'drill.last').read_text().strip()
        self.assertRegex(line, r'^drill \d{4}-\d\d-\d\d \d\d:\d\dZ: copy %s, 2 projects restored, check PASSED$' % self.stamp)
        self.assertEqual(self.scratch(), [], 'the scratch folder must be deleted')
        restores = [c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c]
        self.assertEqual(len(restores), 2)
        self.assertTrue(all('drill-scratch' in c for c in restores), restores)
        self.assertTrue(all('--restore-http-state' not in c or '--credentials revoke' in c for c in restores), restores)
        self.assertTrue(any(c.startswith('office_service ') and ' --install-root ' in c for c in self.rig.calls())
                        or any('office_verify' in c for c in self.rig.calls()))
        status = self.s.run('status').stdout.decode().splitlines()
        self.assertEqual(status[1], line)
        self.assertFalse(self.s.is_running())

    def test_the_scratch_runtime_is_started_once_before_the_first_restore(self):
        self.rig.same_name(True)
        self.assertEqual(self.s.run('drill').returncode, 0)
        calls = self.rig.calls()
        first_restore = next(i for i, line in enumerate(calls) if ' restore-new ' in line and '--help' not in line)
        warm = [i for i, line in enumerate(calls) if line.startswith('office_service run ') and 'drill-scratch' in line]
        self.assertTrue(warm and warm[0] < first_restore, calls)

    def test_the_drill_works_on_a_kit_without_same_name(self):
        self.rig.same_name(False)
        result = self.s.run('drill')
        self.assertEqual(result.returncode, 0, text(result))
        restores = [c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c]
        self.assertEqual(len(restores), 2, restores)
        self.assertTrue(all(re.search(r'restore-new (\w+) \1-drill', c) for c in restores), restores)

    def test_a_failed_check_is_reported_and_the_scratch_is_still_deleted(self):
        self.rig.same_name(True)
        (self.rig.fake / 'verify-fail').write_text('')
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('check FAILED', (self.s.base / 'drill.last').read_text())
        self.assertEqual(self.scratch(), [])

    def test_a_failed_restore_is_reported(self):
        self.rig.same_name(True)
        (self.rig.fake / 'restore-fail').write_text('alpha\n')
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('FAILED', (self.s.base / 'drill.last').read_text())
        self.assertIn('alpha', (self.s.base / 'drill.last').read_text())
        self.assertEqual(self.scratch(), [])

    def test_a_symlinked_scratch_folder_is_refused_and_nothing_is_deleted(self):
        outside = self.rig.top / 'outside'
        outside.mkdir()
        (outside / 'bystander').write_text('keep')
        os.symlink(str(outside), str(self.s.base / 'drill-scratch'))
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['bystander'])

    def test_the_delete_refuses_a_scratch_path_that_became_a_link(self):
        self.rig.same_name(True)
        outside = self.rig.top / 'outside'
        outside.mkdir()
        (self.rig.fake / 'swap-scratch').write_text(str(outside))
        result = self.s.run('drill')
        self.assertIn('NOT deleted', text(result))
        links = [p for p in (self.s.base / 'drill-scratch').iterdir() if p.is_symlink()]
        self.assertEqual(len(links), 1, 'the guarded delete must leave the link alone')
        # kittrial-kmzx r2 T2/O4: a drill whose cleanup failed is a failed drill.
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('FAILED', (self.s.base / 'drill.last').read_text())

    def test_not_on_the_primary(self):
        result = self.p.run('drill')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(' restore-new ' in c and '--help' not in c for c in self.rig.calls()))


# ---------------------------------------------------------------------------------------------------
# kittrial-kmzx r2: one or more tests per request item (kmzx-rc-r1.md 1-18), each failing on r1 (2fa1953b).
# ---------------------------------------------------------------------------------------------------

import signal  # noqa: E402
import stat  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


def machine_env(machine):
    return {'PATH': '%s:/usr/bin:/bin' % machine.rig.bin, 'HOME': str(machine.home), 'LANG': 'C',
            'FAKE_DIR': str(machine.rig.fake), 'FAKE_SSH_HOSTS': str(machine.rig.hosts),
            'TMPDIR': str(machine.rig.tmp), 'TZ': 'America/Toronto'}


def terminal_signals():
    """In the child, before exec: INT, TERM and HUP as a terminal gives them. A test run started with nohup or in the
    background ignores INT or HUP, its children inherit that, and a POSIX shell cannot trap a signal ignored at its
    entry (kittrial-kmzx r4c)."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)


def popen(machine, *args, stdin=subprocess.DEVNULL):
    """orc.sh started in its own process group, so a test can interrupt it as a terminal or systemd would."""
    return subprocess.Popen([SH, str(machine.here / 'orc.sh')] + list(args), cwd=str(machine.here),
                            env=machine_env(machine), stdin=stdin, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True, preexec_fn=terminal_signals)


def wait_for(path, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if os.path.lexists(str(path)):
            return True
        time.sleep(0.1)
    return False


def read(path):
    path = Path(path)
    return path.read_text(errors='replace') if path.is_file() else ''


def tree(top):
    top = Path(top)
    return sorted(str(p.relative_to(top)) for p in top.rglob('*')) if top.is_dir() else None


def systemd_flag(machine, name):
    (machine.home / ('.fake-systemd-' + name)).write_text('')


def enabled(machine, unit):
    return (machine.home / '.fake-systemd-enabled' / unit).exists()


def resum(copy, drop=()):
    """Recompute the hash of every path a copy's SHA256SUMS already lists (less ``drop``), in the same format."""
    import hashlib
    lines = []
    for line in (copy / 'SHA256SUMS').read_text().splitlines():
        name = line[66:]
        if name in drop:
            continue
        lines.append('%s  %s' % (hashlib.sha256((copy / name).read_bytes()).hexdigest(), name))
    (copy / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')


class FifoWatch:
    """A FIFO at ``path`` and a thread that notices when anything opens it for reading (and then unblocks it)."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(str(self.path))
        self.opened = False
        self.stop = False
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()

    def watch(self):
        while not self.stop:
            try:
                fd = os.open(str(self.path), os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                time.sleep(0.05)
                continue
            self.opened = True
            os.close(fd)
            time.sleep(0.05)

    def close(self):
        self.stop = True
        self.thread.join(5)


class TakeOverBase(TwoMachines):
    """TakeOver's starting point (a copy shipped, the primary down, the spare with its unit), without its tests."""

    def setUp(self):
        super().setUp()
        self.rig.open_handover()
        self.rig.same_name(True)
        self.p.service_running()
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        (self.p.home / '.fake-systemd-active').unlink()
        self.service_on(self.s)
        self.original_runtime = tree(self.s.base / 'runtime')
        self.stamp = read(self.s.base / 'copies' / 'last').strip()

    def restores(self):
        return [line for line in self.rig.calls() if ' restore-new ' in line and '--help' not in line]

    def assert_left_as_spare(self, epoch='1'):
        # kittrial-kmzx r3 item 2: after the fence was tried at the new epoch, the rollback keeps that epoch.
        self.assertEqual(self.s.role_now(), ['spare', epoch])
        self.assertFalse(self.s.is_running())
        self.assertEqual(tree(self.s.base / 'runtime'), self.original_runtime)
        self.assertFalse((self.s.base / 'runtime.next').exists())
        self.assertFalse((self.s.base / 'take-over.journal').exists())


class PromotedRuntimeR2(TakeOverBase):
    """Item 1 (O1, Critical): the promoted runtime's persisted paths name its final location."""

    def test_the_promoted_runtime_names_its_own_paths_and_backs_up_from_there(self):
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        rt = self.s.base / 'runtime'
        server = json.loads(read(rt / 'server.json') or '{}')
        self.assertEqual(server.get('data_dir'), str(rt / 'data'))
        self.assertEqual(server.get('listener', {}).get('socket'), str(rt / 'mysql.sock'))
        for name in ('alpha', 'beta'):
            # The restored rows, read where the database configuration says they are.
            self.assertEqual(read(Path(server['data_dir']) / name / 'rows'), 'the rows of %s\n' % name)
            self.assertEqual(read(rt / 'projects' / name / 'backup-target'), str(rt / 'backups' / name))
        for path in rt.rglob('*'):
            if path.is_file():
                self.assertNotIn('runtime.next', read(path), path)
        self.assertIn('db=up', text(self.s.run('status')))
        backup = self.s.run('backup')
        self.assertEqual(backup.returncode, 0, text(backup))
        status = json.loads(read(rt / 'backups' / 'backup-status.json'))
        self.assertEqual(status['status'], 'complete', status)

    def test_the_warm_up_and_every_restore_run_at_the_final_location(self):
        self.assertEqual(self.s.run('take-over').returncode, 0)
        rt = str(self.s.base / 'runtime')
        calls = self.rig.calls()
        warm = [c for c in calls if c.startswith('office_service run ') and '--root %s ' % rt in c]
        first = next(i for i, c in enumerate(calls) if ' restore-new ' in c and '--help' not in c)
        self.assertTrue(warm and calls.index(warm[0]) < first, calls)
        for line in self.restores():
            self.assertIn('--root %s restore-new' % rt, line)
        self.assertFalse(any('--root %s/runtime.next' % self.s.base in c for c in calls), calls)
        self.assertFalse((self.s.base / 'runtime.next.json').exists(), 'KMZX-07: the warm-up settings were left')


class RecoverableTransitionR2(TakeOverBase):
    """Item 2 (O2): an archive name is never replaced; an interrupted take-over rolls back or can be recovered."""

    def test_an_archive_name_in_use_is_never_replaced(self):
        start = time.time()
        made = []
        for second in range(-2, 60):
            name = 'runtime.spare-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(start + second))
            (self.s.base / name).mkdir(exist_ok=True)
            (self.s.base / name / 'sentinel').write_text(name)
            made.append(name)
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        for name in made:
            self.assertEqual(tree(self.s.base / name), ['sentinel'], name)
        new = [p.name for p in self.s.base.iterdir() if p.name.startswith('runtime.spare-') and p.name not in made]
        self.assertEqual(len(new), 1, new)
        self.assertEqual(tree(self.s.base / new[0]), self.original_runtime)
        self.assertIn(new[0], result.stdout.decode())

    def interrupt(self, sig):
        (self.rig.fake / 'restore-hang').write_text('beta\n')
        process = popen(self.s, 'take-over')
        try:
            self.assertTrue(wait_for(self.rig.fake / 'restore-started'), 'the restore of beta never began')
            os.killpg(process.pid, sig)
            out, err = process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        (self.rig.fake / 'restore-hang').unlink()
        return process.returncode, (out + err).decode()

    def test_an_interrupted_take_over_rolls_back(self):
        code, output = self.interrupt(signal.SIGTERM)
        self.assertNotEqual(code, 0, output)
        self.assert_left_as_spare()
        self.assertEqual(len([p for p in self.s.base.iterdir() if p.name.startswith('runtime.next.failed-')]), 1,
                         output)

    def test_a_take_over_killed_outright_is_refused_at_start_until_recovered(self):
        code, output = self.interrupt(signal.SIGKILL)
        self.assertNotEqual(code, 0)
        start = self.s.run('start')
        self.assertNotEqual(start.returncode, 0)
        self.assertIn('recover', start.stderr.decode())
        self.boot(self.s)
        self.assertFalse(self.s.is_running())
        recover = self.s.run('recover')
        self.assertEqual(recover.returncode, 0, text(recover))
        self.assert_left_as_spare()

    def test_a_failed_start_reports_a_confirmed_stop_and_the_kept_runtime(self):
        (self.rig.fake / 'start-fail').write_text('')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assert_left_as_spare(epoch='2')
        failed = [p.name for p in self.s.base.iterdir() if p.name.startswith('runtime.next.failed-')]
        self.assertEqual(len(failed), 1)
        self.assertIn(failed[0], result.stderr.decode())
        self.assertIn('service is stopped (confirmed)', result.stderr.decode())

    # kittrial-kmzx r2, added after the mutant run: r2-O1-runtime-not-checked survived. The service starts, but on
    # a runtime folder that is not the one this take-over restored.
    def test_a_runtime_replaced_at_the_start_is_not_taken_as_the_restored_one(self):
        (self.rig.fake / 'start-replaces').write_text(str(self.s.base / 'runtime'))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('is not the one this take-over restored', result.stderr.decode())
        self.assertEqual(self.s.role_now(), ['spare', '2'])
        self.assertFalse(self.s.is_running())

    # kittrial-kmzx r2, added after the mutant run: r2-O2-stop-unconfirmed survived (stop_service confirms too).
    # Here systemd cannot say after the failed start: putting back must not claim a confirmed stop.
    def test_a_put_back_that_cannot_confirm_the_stop_says_so_and_keeps_the_record(self):
        (self.rig.fake / 'start-fail-unknown').write_text('')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        err = result.stderr.decode()
        self.assertNotIn('stopped (confirmed)', err)
        self.assertIn('did NOT finish', err)
        self.assertTrue((self.s.base / 'take-over.journal').exists())


class TimersFollowRolesR2(TakeOverBase):
    """Item 6 (O3): timers and service management follow the role change; role setup comes before the first start."""

    def setUp(self):
        super().setUp()
        (self.rig.fake / 'operators').write_text('coord\n')

    def timers_on(self):
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        self.assertEqual(self.p.run('timer', 'on').returncode, 0)
        self.assertEqual(self.s.run('timer', 'on').returncode, 0)
        self.assertTrue(enabled(self.p, 'orchestra-office-ship.timer'))
        self.assertTrue(enabled(self.s, 'orchestra-office-drill.timer'))

    def test_take_over_moves_the_timers_with_the_roles(self):
        self.timers_on()
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(enabled(self.s, 'orchestra-office-ship.timer'))
        self.assertFalse(enabled(self.s, 'orchestra-office-drill.timer'))
        self.assertFalse(enabled(self.p, 'orchestra-office-ship.timer'), 'the fenced machine kept shipping')
        self.assertTrue(enabled(self.p, 'orchestra-office-drill.timer'))

    def test_fail_back_moves_them_back(self):
        self.timers_on()
        self.assertEqual(self.s.run('take-over').returncode, 0)
        self.assertEqual(self.s.run('ship').returncode, 0)
        self.assertEqual(self.s.run('stop').returncode, 0)
        self.service_on(self.p)
        result = self.p.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(enabled(self.p, 'orchestra-office-ship.timer'))
        self.assertFalse(enabled(self.p, 'orchestra-office-drill.timer'))
        self.assertFalse(enabled(self.s, 'orchestra-office-ship.timer'))
        self.assertTrue(enabled(self.s, 'orchestra-office-drill.timer'))

    def test_a_promoted_spare_without_a_unit_gets_its_service_unit(self):
        self.assertEqual(self.s.run('service', 'off').returncode, 0)
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        unit = self.s.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        self.assertTrue(unit.is_file())
        self.assertIn(' gate', read(unit))
        self.assertTrue(enabled(self.s, 'orchestra-office.service'))
        self.assertTrue(self.s.is_running(), 'the promoted spare runs as a plain background process')

    def test_setup_names_the_role_step_before_the_first_start(self):
        done = [line for line in ORC.read_text().splitlines() if 'SETUP DONE' in line]
        self.assertEqual(len(done), 1, done)
        self.assertIn('sh orc.sh role', done[0])

    def test_the_readme_fail_back_steps_name_the_timers_and_the_unit(self):
        readme = README.read_text()
        steps = readme[readme.index('**Failing back'):]
        steps = steps[:steps.index('\n## ')] if '\n## ' in steps else steps
        self.assertIn('timer', steps)
        self.assertIn('service', steps)


class DrillCleanupR2(TwoMachines):
    """Item 11 (O4): a drill whose cleanup fails, or that is interrupted, is a failed drill; older configs work."""

    def setUp(self):
        super().setUp()
        self.p.service_running()
        self.assertEqual(self.p.run('ship').returncode, 0)
        self.rig.same_name(True)

    def test_a_drill_whose_scratch_is_not_deleted_fails_and_names_where_it_is(self):
        outside = self.rig.top / 'outside'
        outside.mkdir()
        (self.rig.fake / 'swap-scratch').write_text(str(outside))
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0, text(result))
        line = read(self.s.base / 'drill.last')
        self.assertIn('FAILED', line)
        self.assertIn('NOT deleted', line)
        self.assertIn(str(self.s.base / 'drill-scratch'), line)

    def test_an_older_conf_gets_the_two_drill_ports(self):
        self.assertNotIn('DRILL_', read(self.s.here / 'orc.conf'))
        result = self.s.run('drill')
        self.assertEqual(result.returncode, 0, text(result))
        calls = self.rig.calls()
        self.assertTrue(any('prepare' in c and '--db-port 13317' in c for c in calls), calls)
        self.assertTrue(any(c.startswith('office_service run ') and '--port 7453 ' in c for c in calls), calls)

    def test_an_interrupted_drill_cleans_up_and_records_a_failure(self):
        (self.rig.fake / 'restore-hang').write_text('beta\n')
        process = popen(self.s, 'drill')
        try:
            self.assertTrue(wait_for(self.rig.fake / 'restore-started'))
            os.killpg(process.pid, signal.SIGTERM)
            out, err = process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        self.assertNotEqual(process.returncode, 0)
        folder = self.s.base / 'drill-scratch'
        self.assertEqual(sorted(p.name for p in folder.iterdir()) if folder.is_dir() else [], [])
        self.assertIn('FAILED', read(self.s.base / 'drill.last'))
        self.assertIn('interrupted', read(self.s.base / 'drill.last'))

    # kittrial-kmzx r2, added after the mutant run: r2-O4-cleanup-failure-passes survived (the scratch was swapped
    # during a restore, so the check failed first). Here the check PASSES and only the delete fails.
    def test_a_drill_that_passes_but_cannot_delete_its_scratch_fails(self):
        outside = self.rig.top / 'outside'
        outside.mkdir()
        (self.rig.fake / 'swap-scratch-at-verify').write_text(str(outside))
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0, text(result))
        line = read(self.s.base / 'drill.last')
        self.assertIn('check PASSED', line)
        self.assertIn('NOT deleted', line)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), [], 'the delete followed the link')


class CredentialReportR2(TakeOverBase):
    """Item 13 (O5): only this run's evidence, and what James must reconcile from another record."""

    def test_the_report_says_which_revocations_to_reconcile(self):
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        out = result.stdout.decode()
        self.assertIn('came back enabled', out)
        self.assertIn('after copy %s' % self.stamp, out)
        self.assertIn('former primary', out)

    def test_an_earlier_runs_web_output_is_never_shown(self):
        (self.s.base / 'logs' / 'take-over-http.out').write_text('STALE LINE FROM AN EARLIER RUN\n')
        # The first project fails, so this run never reaches the web-state restore that would overwrite the file.
        (self.rig.fake / 'restore-fail').write_text('alpha\n')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('STALE LINE', text(result))
        self.assertNotIn('STALE LINE', read(self.s.base / 'logs' / 'take-over-http.out'))


class LegacyUnitR2(TwoMachines):
    """Item 3 (O6): an existing unit without the gate is migrated, installed AND loaded, before the pair is joined."""

    def legacy_unit(self, machine):
        unit = machine.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text('# Written by an earlier orc.sh service on (no role gate)\n[Service]\nType=simple\n'
                        'ExecStart=/bin/true\n\n[Install]\nWantedBy=default.target\n')
        env = machine_env(machine)
        for args in (['daemon-reload'], ['enable', 'orchestra-office.service']):
            subprocess.run(['systemctl', '--user'] + args, env=env, check=True)
        return unit

    def test_setting_the_role_migrates_a_legacy_unit(self):
        (self.s.base / 'role').unlink()
        unit = self.legacy_unit(self.s)
        result = self.s.run('role', 'spare')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertRegex(read(unit), r'(?m)^ExecStartPre=.*orc\.sh"? gate$')
        self.boot(self.s)
        self.assertFalse(self.s.is_running(), 'systemd started a spare through a legacy unit')

    def test_a_spare_with_a_legacy_unit_migrates_it_before_it_takes_a_copy(self):
        self.legacy_unit(self.s)
        self.p.service_running()
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        self.boot(self.s)
        self.assertFalse(self.s.is_running(), 'systemd started a spare through a legacy unit')

    def test_a_primary_with_a_legacy_unit_migrates_it_when_it_ships(self):
        self.legacy_unit(self.p)
        (self.p.home / '.fake-systemd-active').write_text('')
        self.assertEqual(self.p.run('ship').returncode, 0)
        (self.p.home / '.fake-systemd-active').unlink()
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        self.boot(self.p)
        self.assertFalse(self.p.is_running(), 'the old primary booted through a legacy unit')

    def test_a_migration_that_systemd_does_not_load_refuses(self):
        (self.s.base / 'role').unlink()
        self.legacy_unit(self.s)
        systemd_flag(self.s, 'reload-fail')
        result = self.s.run('role', 'spare')
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.s.role_now())

    # kittrial-kmzx r2, added after the mutant run: r2-O6-loaded-not-verified survived (a reload that FAILS was the
    # only case). Here the reload says it worked but systemd still runs the old unit.
    def test_a_reload_that_leaves_the_old_unit_loaded_refuses(self):
        (self.s.base / 'role').unlink()
        self.legacy_unit(self.s)
        systemd_flag(self.s, 'reload-stale')
        result = self.s.run('role', 'spare')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('after a reload', result.stderr.decode())
        self.assertIsNone(self.s.role_now())


class OverrideBindingR2(TwoMachines):
    """Item 3 (O7): an override is bound to one start attempt and the epoch; an empty PEER needs SINGLE_MACHINE."""

    def test_a_left_over_override_never_authorises_a_later_boot(self):
        self.service_on(self.p)
        self.unreachable(self.s)
        (self.p.base / 'gate.override').write_text('1 an override some earlier start left behind\n')
        self.boot(self.p)
        self.assertFalse(self.p.is_running(), 'a leftover override authorised an unattended boot')

    def test_the_override_is_gone_after_the_start_whatever_happens(self):
        self.service_on(self.p)
        result = self.p.run('start', '--spare-is-stopped', 'spare off for a disk swap')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse((self.p.base / 'gate.override').exists())
        self.assertEqual(self.p.run('stop').returncode, 0)
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        self.assertNotEqual(self.p.run('start', '--spare-is-stopped', 'again').returncode, 0)
        self.assertFalse((self.p.base / 'gate.override').exists())

    def test_an_empty_peer_starts_only_on_a_single_machine_installation(self):
        self.p.conf()
        self.service_on(self.p)
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SINGLE_MACHINE', result.stderr.decode())
        self.assertFalse(self.p.is_running())
        self.p.conf(SINGLE_MACHINE='yes')
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.p.is_running())


class ConfirmedStopR2(TakeOverBase):
    """Item 4 (O8): unknown is unknown, peer answers are validated, failed stops and fences propagate."""

    def test_an_unknown_service_state_is_reported_as_unknown(self):
        systemd_flag(self.s, 'unknown')
        out = self.s.run('role').stdout.decode().strip().splitlines()
        self.assertEqual(out[-1], 'role=spare epoch=1 service=unknown')

    def test_take_over_refuses_a_primary_that_cannot_say_it_is_stopped(self):
        self.service_on(self.p)
        systemd_flag(self.p, 'unknown')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.restores(), [])
        self.assert_left_as_spare()

    def test_a_malformed_peer_answer_is_not_trusted(self):
        liar = self.rig.top / 'liar.sh'
        liar.write_text('echo "role=banana epoch=1 service=stopped"\n')
        self.p.conf(PEER='spare', PEER_ORC=str(liar))
        self.service_on(self.p)
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.p.is_running())

    def test_a_failed_fence_stops_the_take_over(self):
        wrapper = self.rig.top / 'fence-fails.sh'
        wrapper.write_text('case "$1" in fence) echo "fence: refused (fixture)" >&2; exit 1 ;; esac\n'
                           'exec sh %s "$@"\n' % (self.p.here / 'orc.sh'))
        self.s.conf(PEER='primary', PEER_ORC=str(wrapper))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assert_left_as_spare(epoch='2')
        self.assertEqual(self.p.role_now(), ['primary', '1'])

    def test_a_failed_stop_is_not_reported_as_stopped_by_ship(self):
        self.p.service_running()
        systemd_flag(self.p, 'stop-fail')
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        result = self.p.run('ship')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('this one is stopped and fenced', text(result))
        self.assertIn('still running', text(result))
        self.assertEqual(self.p.role_now(), ['fenced', '2'])

    def test_the_fence_command_fails_when_its_stop_fails(self):
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        self.p.service_running()
        systemd_flag(self.p, 'stop-fail')
        result = self.p.run('fence', '5')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('still running', text(result))

    # kittrial-kmzx r2, added after the mutant run: r2-O8-fence-unconfirmed survived (the failed fence exited 1).
    # Here the other machine answers 0 but never says its service is confirmed stopped.
    def test_a_fence_answer_without_the_confirmed_stop_stops_the_take_over(self):
        wrapper = self.rig.top / 'fence-unconfirmed.sh'
        wrapper.write_text('case "$1" in fence) echo "fenced, I think"; exit 0 ;; esac\n'
                           'exec sh %s "$@"\n' % (self.p.here / 'orc.sh'))
        self.s.conf(PEER='primary', PEER_ORC=str(wrapper))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('could not be fenced', result.stderr.decode())
        self.assert_left_as_spare(epoch='2')


class EpochsR2(TwoMachines):
    """Item 5 (O9): epochs never go backwards; a stale primary is handled explicitly; stale fences refuse."""

    def setUp(self):
        super().setUp()
        self.p.role('primary 2 2026-12-22T01:00:00Z')
        self.p.service_running()

    def test_ship_fences_a_stale_returning_primary_instead_of_itself(self):
        self.s.role('primary 1 2026-12-22T00:00:00Z')
        result = self.p.run('ship')
        self.assertEqual(self.p.role_now(), ['primary', '2'], text(result))
        self.assertTrue(self.p.is_running())
        self.assertEqual(self.s.role_now(), ['fenced', '2'])
        self.assertEqual(result.returncode, 0, text(result))

    def test_equal_epochs_refuse_and_fence_neither(self):
        self.s.role('primary 2 2026-12-22T00:00:00Z')
        result = self.p.run('ship')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.p.role_now(), ['primary', '2'])
        self.assertEqual(self.s.role_now(), ['primary', '2'])
        self.assertTrue(self.p.is_running())

    def test_a_stale_or_equal_fence_is_refused_and_changes_nothing(self):
        # OWN-FENCE-1 (kmzx-rc-r1.md item 12): the fence epoch comparison.
        for epoch in ('1', '2'):
            result = self.p.run('fence', epoch)
            self.assertNotEqual(result.returncode, 0, epoch)
            self.assertEqual(self.p.role_now(), ['primary', '2'])
            self.assertTrue(self.p.is_running())


class RoleMarkerR2(TwoMachines):
    """Item 7 (KMZX-01): the role marker is never followed through a link; unreadable is an error."""

    def test_a_symlinked_marker_is_refused(self):
        outside = self.rig.top / 'forged-role'
        outside.write_text('primary 99 2026-12-22T00:00:00Z\n')
        (self.p.base / 'role').unlink()
        os.symlink(str(outside), str(self.p.base / 'role'))
        self.service_on(self.p)
        result = self.p.run('role')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('epoch=99', text(result))
        self.assertNotEqual(self.p.run('start').returncode, 0)
        self.assertFalse(self.p.is_running())

    @unittest.skipIf(root_here(), 'root reads a mode-000 file')
    def test_an_unreadable_marker_is_an_error(self):
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        marker = self.p.base / 'role'
        marker.chmod(0)
        # A script under test may have replaced the marker; put the mode back only on the file still there.
        self.addCleanup(lambda: marker.chmod(0o600) if marker.is_file() and not marker.is_symlink() else None)
        result = self.p.run('role')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('role=none', text(result))


class ManifestR2(ShipRig):
    """Items 8 and 10 (KMZX-02, O10, O11): the manifest is checked before use; the records and the web pair too."""

    def copy_dir(self):
        return self.s.base / 'copies' / self.copies()[-1]

    def bundle(self, stamp, mutate):
        self.assertEqual(self.ship().returncode, 0)
        src = self.copy_dir()
        work = self.rig.top / 'send' / stamp
        shutil.copytree(str(src), str(work))
        mutate(work)
        out = self.rig.top / 'send.tar'
        with tarfile.open(str(out), 'w') as tar:
            tar.add(str(work), arcname=stamp)
        return out.read_bytes()

    def test_receive_refuses_a_manifest_path_outside_the_copy_without_opening_it(self):
        stamp = '20991231T000000Z'
        watch = FifoWatch(self.s.base / 'copies' / 'incoming' / 'outside-fifo')
        self.addCleanup(watch.close)

        def outside(work):
            with (work / 'SHA256SUMS').open('a') as sums:
                sums.write('0' * 64 + '  ../../outside-fifo\n')
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, outside))
        time.sleep(0.3)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(watch.opened, 'receive opened a path outside the copy before checking the manifest')
        self.assertNotIn(stamp, self.copies())

    def test_take_over_passes_over_a_stored_manifest_path_outside_without_opening_it(self):
        self.assertEqual(self.ship().returncode, 0)
        watch = FifoWatch(self.s.base / 'copies' / 'outside-fifo')
        self.addCleanup(watch.close)
        with (self.copy_dir() / 'SHA256SUMS').open('a') as sums:
            sums.write('0' * 64 + '  ../outside-fifo\n')
        self.s.conf(PEER='nowhere', PEER_ORC='/nowhere/orc.sh', HANDOVER='on')
        self.rig.same_name(True)
        result = self.s.run('take-over', '--primary-is-off', 'fixture')
        time.sleep(0.3)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(watch.opened, 'take-over opened a path outside the copy')

    def test_a_malformed_manifest_line_is_refused(self):
        stamp = '20991231T000000Z'

        def malformed(work):
            with (work / 'SHA256SUMS').open('a') as sums:
                sums.write('not a checksum line\n')
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, malformed))
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(stamp, self.copies())

    def test_a_nested_sha256sums_is_listed_and_checked(self):
        self.assertEqual(self.ship().returncode, 0)
        copy = self.copy_dir()
        self.assertIn('./alpha/SHA256SUMS', read(copy / 'SHA256SUMS'))
        (copy / 'alpha' / 'SHA256SUMS').write_text('changed after arrival\n')
        self.s.conf(PEER='nowhere', PEER_ORC='/nowhere/orc.sh', HANDOVER='on')
        self.rig.same_name(True)
        result = self.s.run('take-over', '--primary-is-off', 'fixture')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('copy %s does not check out' % copy.name, text(result))
        self.assertFalse([c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c])

    def test_ship_refuses_a_set_without_the_web_state(self):
        (self.rig.fake / 'no-http').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('web state', result.stderr.decode())
        self.assertEqual(self.copies(), [])

    def test_ship_refuses_a_leftover_web_pair_the_backup_did_not_write(self):
        self.assertEqual(self.ship().returncode, 0)
        before = self.copies()
        time.sleep(1.1)
        (self.rig.fake / 'no-http').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.copies(), before)

    def test_a_copy_whose_run_record_leaves_a_project_out_is_refused(self):
        (self.rig.fake / 'copy-drops').write_text('beta\n')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.copies(), [])

    def test_take_over_never_selects_a_copy_without_the_web_state(self):
        self.assertEqual(self.ship().returncode, 0)
        copy = self.copy_dir()
        (copy / 'http-state.json').unlink()
        resum(copy, drop=('./http-state.json',))
        self.s.conf(PEER='nowhere', PEER_ORC='/nowhere/orc.sh', HANDOVER='on')
        self.rig.same_name(True)
        result = self.s.run('take-over', '--primary-is-off', 'fixture')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c], [])

    def test_a_project_name_that_is_not_a_name_is_never_restored(self):
        self.assertEqual(self.ship().returncode, 0)
        copy = self.copy_dir()
        status = json.loads(read(copy / 'backup-status.json'))
        status['projects'].append({'name': '*', 'status': 'complete', 'completed_at': '2026-12-22T00:00:00Z',
                                   'pair': {'native': 'backups/*', 'coordination': 'backups/*.coordination.json'}})
        (copy / 'backup-status.json').write_text(json.dumps(status))
        resum(copy)
        self.s.conf(PEER='nowhere', PEER_ORC='/nowhere/orc.sh', HANDOVER='on')
        self.rig.same_name(True)
        result = self.s.run('take-over', '--primary-is-off', 'fixture')
        self.assertNotEqual(result.returncode, 0)
        restores = [c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c]
        self.assertFalse([c for c in restores if 'orc.conf' in c or ' * ' in c or 'orc.sh' in c], restores)
        self.assertEqual(restores, [])

    # kittrial-kmzx r2, added after the mutant run: r2-O10-records-unvalidated, r2-O10-no-web-state-ok,
    # r2-KMZX02-takeover-unchecked-in-place and r2-KMZX03-name-unchecked survived: each check had another layer
    # behind it for every fixture case. These cases reach exactly that check.
    def test_receive_refuses_a_run_record_the_kit_rejects(self):
        stamp = '20991231T000000Z'

        def not_a_run(work):
            run = json.loads((work / 'backup-copy-run.json').read_text())
            run['kind'] = 'something-else'
            (work / 'backup-copy-run.json').write_text(json.dumps(run))
            resum(work)
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, not_a_run))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not a valid copy-run record', result.stderr.decode())
        self.assertNotIn(stamp, self.copies())

    def test_ship_refuses_a_degraded_web_state(self):
        (self.rig.fake / 'http-degraded').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('web state', result.stderr.decode())
        self.assertEqual(self.copies(), [])

    def test_ship_refuses_a_backup_that_names_a_project_that_is_not_a_name(self):
        self.rig.projects('alpha', 'Beta')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('NOT SHIPPED', text(result))
        self.assertEqual(self.copies(), [])

    def test_take_over_refuses_a_copy_that_changed_after_it_was_selected(self):
        self.assertEqual(self.ship().returncode, 0)
        copy = self.copy_dir()
        (self.rig.fake / 'run-alters-file').write_text(str(copy / 'alpha' / 'native.bin'))
        self.s.conf(PEER='nowhere', PEER_ORC='/nowhere/orc.sh', HANDOVER='on')
        self.rig.same_name(True)
        result = self.s.run('take-over', '--primary-is-off', 'fixture')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.rig.fake / 'run-alters-file').exists(), 'the warm-up never ran')
        self.assertIn('does not check out where it was copied', result.stderr.decode())
        self.assertEqual([c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c], [])


class QuotingR2(ShipRig):
    """Item 9 (KMZX-03, O14) and 17 (KMZX-05): ssh options end before the host; names, statuses and units are safe."""

    def test_every_ssh_call_ends_its_options_before_the_host(self):
        self.assertEqual(self.ship().returncode, 0)
        lines = read(self.rig.fake / 'ssh-argv.log').splitlines()
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r'<--><(spare|primary)><', line)

    def test_a_peer_name_that_looks_like_an_option_is_refused(self):
        canary = self.rig.top / 'canary'
        self.p.conf(PEER='-oProxyCommand=touch %s' % canary, PEER_ORC=str(self.s.here / 'orc.sh'))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(canary.exists(), 'ssh ran a ProxyCommand from PEER')
        self.assertEqual(read(self.rig.fake / 'ssh-argv.log'), '')

    @unittest.skipIf(root_here(), 'root reads a mode-000 file')
    def test_a_file_the_checksums_cannot_read_stops_the_ship(self):
        (self.rig.fake / 'unreadable-copy').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('NOT SHIPPED', text(result))
        self.assertEqual(self.copies(), [])

    def test_a_unit_in_a_folder_with_a_space_starts_through_its_gate(self):
        spaced = self.p.home / 'orc dir'
        spaced.mkdir()
        for name in ('orc.sh', 'orc.conf'):
            shutil.copy2(str(self.p.here / name), str(spaced / name))
        self.p.here = spaced
        self.p.conf(PEER='spare', PEER_ORC=str(self.s.here / 'orc.sh'))
        (self.p.home / '.fake-systemd-active').unlink()
        unit = self.p.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        unit.unlink()
        result = self.p.run('service', 'on')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn('"%s"' % (spaced / 'orc.sh'), read(unit))
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.p.is_running())

    def test_an_address_that_is_not_a_host_name_is_refused(self):
        self.p.conf(MODE='http', ADDRESS="'evil\",\"injected\":true,\"x\":\"'")
        (self.p.home / '.fake-systemd-active').unlink()
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('injected', read(self.p.base / 'office.json'))

    def test_a_reason_with_a_newline_is_one_log_line(self):
        self.p.conf(PEER='nowhere', PEER_ORC='/nowhere/orc.sh')
        (self.p.home / '.fake-systemd-active').unlink()
        self.p.run('start', '--spare-is-stopped', 'line one\nforged line')
        for line in read(self.p.base / 'logs' / 'role.log').splitlines():
            self.assertFalse(line.startswith('forged'), line)

    def test_a_home_with_a_space_gets_a_quoted_base(self):
        home = self.rig.top / 'home with space'
        here = home / 'orc'
        here.mkdir(parents=True)
        shutil.copy2(str(ORC), str(here / 'orc.sh'))
        env = {'PATH': '%s:/usr/bin:/bin' % self.rig.bin, 'HOME': str(home), 'LANG': 'C',
               'FAKE_DIR': str(self.rig.fake), 'FAKE_SSH_HOSTS': str(self.rig.hosts)}
        first = subprocess.run([SH, str(here / 'orc.sh')], cwd=str(here), env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
        self.assertEqual(first.returncode, 0, text(first))
        second = subprocess.run([SH, str(here / 'orc.sh'), 'role'], cwd=str(here), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        self.assertNotIn('not found', text(second))
        self.assertEqual(second.returncode, 0, text(second))
        probe = subprocess.run([SH, '-c', '. ./orc.conf; printf %s "$BASE"'], cwd=str(here), env=env,
                               stdout=subprocess.PIPE)
        self.assertEqual(probe.stdout.decode(), str(home / 'orchestra-office'))

    def test_orc_conf_is_private_from_its_first_write(self):
        conf = self.p.here / 'orc.conf'
        conf.unlink()
        subprocess.run([SH, str(self.p.here / 'orc.sh')], cwd=str(self.p.here), env=machine_env(self.p),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, preexec_fn=lambda: os.umask(0o022))
        self.assertTrue(conf.is_file())
        self.assertEqual(conf.stat().st_mode & 0o077, 0)

    # kittrial-kmzx r2, added after the mutant run: r2-KMZX03-tar-status-lost survived. tar on the shipping side
    # fails AFTER writing a whole stream, so the spare takes it and ssh says 0: only tar's own status tells.
    def test_a_failed_tar_on_the_shipping_side_stops_the_ship(self):
        real = shutil.which('tar', path='/usr/bin:/bin')
        wrapper = self.rig.bin / 'tar'
        write_exec(wrapper, '#!/bin/sh\n%s "$@"; rc=$?\n'
                            'case " $* " in *" -cf "*) [ -f "$FAKE_DIR/tar-fails" ] && exit 2 ;; esac\n'
                            'exit $rc\n' % real)
        self.addCleanup(lambda: wrapper.unlink() if wrapper.exists() else None)
        (self.rig.fake / 'tar-fails').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('NOT SHIPPED', text(result))
        self.assertFalse((self.p.base / 'ship.last').exists())


class StagingAndTransferR2(ShipRig):
    """Items 14-16 and 18 (O12, O13, O15, KMZX-06)."""

    def test_ship_refuses_a_staging_folder_that_is_a_link(self):
        outside = self.rig.top / 'outside'
        outside.mkdir()
        os.symlink(str(outside), str(self.p.base / 'ship'))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.copies(), [])

    @unittest.skipIf(root_here(), 'root removes anything')
    def test_a_copy_that_cannot_be_pruned_is_reported(self):
        folder = self.s.base / 'copies'
        folder.mkdir(parents=True)
        old = ['202612%02dT%02d0000Z' % (1 + i // 24, i % 24) for i in range(48)]
        for name in old:
            (folder / name).mkdir()
        stuck = folder / old[0] / 'locked'
        stuck.mkdir()
        (stuck / 'file').write_text('x')
        stuck.chmod(0o500)
        self.addCleanup(stuck.chmod, 0o700)
        result = self.ship()
        self.assertIn('could not remove', text(result) + read(self.p.base / 'logs' / 'ship-send.out'))

    def test_sub_second_mtimes_survive_the_ship(self):
        self.assertEqual(self.ship().returncode, 0)
        copy = self.s.base / 'copies' / self.copies()[-1]
        self.assertEqual((copy / 'alpha' / 'native.bin').stat().st_mtime_ns, 1766400000123456789)

    def test_an_interrupted_receive_leaves_no_partial_folder(self):
        stamp = '20991231T000000Z'
        process = popen(self.s, 'receive', stamp, stdin=subprocess.PIPE)
        part = self.s.base / 'copies' / 'incoming' / (stamp + '.partial')
        try:
            process.stdin.write(b'x' * 100)      # part of a tar header: tar waits for the rest
            process.stdin.flush()
            self.assertTrue(wait_for(part, 30))
            time.sleep(0.3)
            os.killpg(process.pid, signal.SIGTERM)
            process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        self.assertFalse(part.exists(), 'receive left its partial folder after SIGTERM')


# ---------------------------------------------------------------------------------------------------
# kittrial-kmzx r3 (RC office2m r2, scope ruling S-OFF): MUST 1-7, SHOULD 9-11.
# ---------------------------------------------------------------------------------------------------

ACK = 'FENCED at epoch %s; service stopped (confirmed)'


def serving(root):
    """True when a process holds ``root``/office-service.lock, the kit's runtime lock (a supervisor serves it).
    Asked through flock(1), as orc.sh asks it, so this test process needs no fcntl (the W-01 no-fcntl proof)."""
    lock = Path(root) / 'office-service.lock'
    if not lock.is_file():
        return False
    done = subprocess.run(['flock', '-n', '-E', '75', str(lock), 'true'], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL)
    return done.returncode == 75


def alive(pid):
    try:
        with open('/proc/%d/stat' % pid) as handle:
            return handle.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


def run_pids(rig, root):
    """The pids of the fake service processes that ran for ``root``."""
    found = []
    for line in read(rig.fake / 'run-pids').splitlines():
        pid, _, where = line.partition(' ')
        if where == str(root):
            found.append(int(pid))
    return found


class Hold:
    """The next ``ssh HOST sh ORC role`` waits (fake ssh) until ``release``: a point inside a start or a gate."""

    def __init__(self, rig):
        self.fifo = rig.fake / 'ssh-hold'
        self.held = rig.fake / 'ssh-held'
        os.mkfifo(str(self.fifo))

    def wait(self):
        return wait_for(self.held, 30)

    def release(self):
        for name in os.listdir(str(self.fifo.parent)):
            if name.startswith('ssh-hold.'):
                try:
                    fd = os.open(str(self.fifo.parent / name), os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    continue
                os.close(fd)


def finish(process, timeout=120):
    if process.stdin is not None and process.stdin.closed:
        process.stdin = None                    # the test closed it after feeding the stream
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        out, err = process.communicate()
    return process.returncode, out.decode(), err.decode()


class OneLockR3(TwoMachines):
    """Item 1 (C-R2-01, C-R2-11): one flock on BASE/orc.lock from the first state read to the last state write."""

    def overlap(self):
        hold = Hold(self.rig)
        start = popen(self.p, 'start')
        try:
            self.assertTrue(hold.wait(), 'the start never asked the other machine for its role')
            fence = popen(self.p, 'fence', '2')
            time.sleep(2)
            fence_waited = fence.poll() is None
        finally:
            hold.release()
        start_rc, start_out, start_err = finish(start)
        fence_rc, fence_out, fence_err = finish(fence)
        return fence_waited, (fence_rc, fence_out, fence_err), (start_rc, start_out + start_err)

    def assert_fenced_and_stopped(self, fence_waited, fence, start):
        rc, out, err = fence
        self.assertTrue(fence_waited, 'the fence did not wait for the start that held the lock: %s' % (out + err))
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.strip().splitlines()[-1:], [ACK % 2], out + err)
        self.assertEqual(self.p.role_now(), ['fenced', '2'])
        self.assertFalse(self.p.is_running(), start)
        self.assertFalse(serving(self.p.base / 'runtime'), 'a fenced machine serves its runtime: %s' % (start,))

    def test_a_fence_during_a_background_start_waits_and_stops_what_the_start_registered(self):
        self.assert_fenced_and_stopped(*self.overlap())

    def test_a_fence_during_a_systemd_start_waits_and_stops_what_the_start_registered(self):
        self.service_on(self.p)
        self.assert_fenced_and_stopped(*self.overlap())


class ReceiveUnderTheLockR3(ShipRig):
    """Item 1 (C-R2-11): receive holds the lock through publication, re-checks the role, and never nests a copy."""

    bundle = Receive.bundle

    def test_two_receives_of_one_stamp_publish_one_copy_and_never_nest(self):
        stamp = '20261222T120000Z'
        data = self.bundle(stamp)
        first = popen(self.s, 'receive', stamp, stdin=subprocess.PIPE)
        part = self.s.base / 'copies' / 'incoming' / (stamp + '.partial')
        try:
            self.assertTrue(wait_for(part, 30), 'the first receive never reserved its partial folder')
            feed = self.rig.top / 'second.tar'
            feed.write_bytes(data)
            with open(str(feed), 'rb') as stdin:
                second = popen(self.s, 'receive', stamp, stdin=stdin)
            time.sleep(2)
            second_waited = second.poll() is None
            first.stdin.write(data)
            first.stdin.close()
        except BaseException:
            os.killpg(first.pid, signal.SIGKILL)
            raise
        first_rc, first_out, first_err = finish(first)
        second_rc, second_out, second_err = finish(second)
        self.assertEqual(first_rc, 0, first_out + first_err)
        self.assertTrue(second_waited, 'the second receive did not wait for the first: ' + second_out + second_err)
        self.assertNotEqual(second_rc, 0)
        self.assertIn('already here', second_err)
        self.assertEqual(self.copies(), [stamp])
        self.assertFalse((self.s.base / 'copies' / stamp / stamp).exists(), 'a copy was nested inside the other')

    def test_receive_checks_the_role_again_just_before_it_publishes(self):
        stamp = '20261222T120000Z'
        data = self.bundle(stamp)
        process = popen(self.s, 'receive', stamp, stdin=subprocess.PIPE)
        part = self.s.base / 'copies' / 'incoming' / (stamp + '.partial')
        try:
            self.assertTrue(wait_for(part, 30))
            # The marker changes while the copy is on its way (not through orc.sh: no lock is asked for it).
            self.s.role('primary 2 2026-12-22T01:00:00Z')
            process.stdin.write(data)
            process.stdin.close()
        except BaseException:
            os.killpg(process.pid, signal.SIGKILL)
            raise
        rc, out, err = finish(process)
        self.assertNotEqual(rc, 0, out + err)
        self.assertEqual(self.copies(), [])


class TransitionRecordR3(TakeOverBase):
    """Item 2 (C-R2-02): a durable journal parsed as data, no-replace moves, and an epoch that never goes down."""

    def killed(self):
        (self.rig.fake / 'restore-hang').write_text('beta\n')
        process = popen(self.s, 'take-over')
        try:
            self.assertTrue(wait_for(self.rig.fake / 'restore-started'), 'the restore of beta never began')
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        (self.rig.fake / 'restore-hang').unlink()
        journal = self.s.base / 'take-over.journal'
        self.assertTrue(journal.is_file())
        return journal

    def aside(self):
        found = [p for p in self.s.base.iterdir() if p.name.startswith('runtime.spare-')]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def set_journal(self, journal, key, value):
        lines = [line for line in journal.read_text().splitlines() if not line.startswith(key + '=')]
        journal.write_text('\n'.join(lines + ['%s=%s' % (key, value)]) + '\n')

    def test_recover_reads_the_journal_as_data_and_never_runs_it(self):
        journal = self.killed()
        sentinel = self.rig.top / 'ran'
        self.set_journal(journal, 'J_ASIDE', '$(touch %s)' % sentinel)
        result = self.s.run('recover')
        self.assertFalse(sentinel.exists(), 'recover ran text from the journal as shell code')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertTrue(journal.exists())

    def test_recover_refuses_an_archive_outside_this_installation(self):
        journal = self.killed()
        outside = self.rig.top / 'outside'
        (outside / 'data').mkdir(parents=True)
        (outside / 'data' / 'keep').write_text('not ours')
        self.set_journal(journal, 'J_ASIDE', str(outside))
        result = self.s.run('recover')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(read(outside / 'data' / 'keep'), 'not ours')
        self.assertTrue(journal.exists())

    def test_recover_refuses_an_archive_that_is_not_the_runtime_it_set_aside(self):
        journal = self.killed()
        aside = self.aside()
        aside.rename(aside.with_name('the-real-one'))
        (aside / 'impostor').mkdir(parents=True)
        result = self.s.run('recover')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertFalse((self.s.base / 'runtime' / 'impostor').exists(), 'another folder was put back as the runtime')
        self.assertTrue(journal.exists())

    # r3, after the mutant run: r3-2-archive-not-confined survived, as the identity check also refuses the folder
    # above. Here the journal names a folder outside with ITS identity, so only the confinement can refuse it.
    def test_recover_refuses_an_archive_outside_even_with_its_identity_recorded(self):
        journal = self.killed()
        outside = self.rig.top / 'outside'
        (outside / 'data').mkdir(parents=True)
        (outside / 'data' / 'keep').write_text('not ours')
        st = os.lstat(str(outside))
        self.set_journal(journal, 'J_ASIDE', str(outside))
        self.set_journal(journal, 'J_ASIDE_ID', '%d:%d' % (st.st_dev, st.st_ino))
        result = self.s.run('recover')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('names an archive that is not the runtime this take-over set aside', text(result))
        self.assertEqual(read(outside / 'data' / 'keep'), 'not ours')
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['data'])
        self.assertTrue(journal.exists())

    # r3, after the mutant run: r2-O2-stop-unconfirmed survived (codex C-R2-02 shows it is not equivalent). Here
    # systemd says stopped at the first look and running at the second: putting back must stop, not move folders.
    def test_put_back_looks_again_and_stops_when_the_service_is_then_running(self):
        journal = self.killed()
        aside = self.aside()
        (self.rig.fake / 'is-active-seq').write_text('inactive\nactive\n')
        result = self.s.run('recover')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not put things back', text(result))
        self.assertNotIn('RECOVERED', text(result))
        self.assertTrue(aside.is_dir(), 'the runtime set aside was moved although the service was seen running')
        self.assertTrue(journal.exists())

    def test_recover_refuses_a_journal_step_it_does_not_know(self):
        journal = self.killed()
        self.set_journal(journal, 'J_STEP', 'sideways')
        result = self.s.run('recover')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertTrue(journal.exists())
        self.assertTrue(self.aside().is_dir())

    def test_a_failed_take_over_after_the_fence_keeps_the_new_epoch(self):
        (self.rig.fake / 'start-fail').write_text('')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.p.role_now(), ['fenced', '2'])
        self.assertEqual(self.s.role_now(), ['spare', '2'], 'the rollback took the epoch back down')

    def test_a_primary_marker_that_cannot_be_written_goes_through_the_rollback(self):
        wrapper = self.rig.top / 'fence-then-break-the-marker.sh'
        marker = self.s.base / 'role'
        wrapper.write_text('sh %s "$@"; rc=$?\ncase "$1" in fence) rm -f %s; mkdir %s %s.new ;; esac\nexit $rc\n'
                           % (self.p.here / 'orc.sh', marker, marker, marker))
        self.s.conf(PEER='primary', PEER_ORC=str(wrapper))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('TAKE-OVER FAILED', result.stderr.decode())
        self.assertFalse(self.s.is_running())
        self.assertEqual(tree(self.s.base / 'runtime'), self.original_runtime,
                         'the spare\'s own runtime was not put back')


class SafetyFirstR3(TakeOverBase):
    """Item 3 (C-R2-03, A-R2-01): stop and confirm the writer before any timer work; timers never undo a role."""

    def setUp(self):
        super().setUp()
        (self.rig.fake / 'operators').write_text('coord\n')

    def primary_running_with_timers(self):
        self.p.role('primary 1 2026-12-22T00:00:00Z')
        self.service_on(self.p)
        self.assertEqual(self.p.run('timer', 'on').returncode, 0)
        self.assertEqual(self.p.run('start').returncode, 0)
        self.assertTrue(self.p.is_running())

    def test_fence_stops_the_service_even_when_systemd_refuses_the_timers(self):
        self.primary_running_with_timers()
        systemd_flag(self.p, 'enable-fail')
        result = self.p.run('fence', '5')
        self.assertFalse(self.p.is_running(), 'the timer failure came before the stop: ' + text(result))
        self.assertEqual(self.p.role_now(), ['fenced', '5'])
        self.assertEqual(result.stdout.decode().strip().splitlines()[-1:], [ACK % 5], text(result))
        self.assertIn('WARNING', result.stderr.decode())

    def test_ship_fences_itself_and_stops_before_the_timers(self):
        self.primary_running_with_timers()
        systemd_flag(self.p, 'enable-fail')
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        result = self.p.run('ship')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.p.is_running(), 'the timer failure came before the stop: ' + text(result))
        self.assertEqual(self.p.role_now(), ['fenced', '2'])

    def test_the_gate_fencing_itself_sets_the_timers_to_fenced(self):
        self.primary_running_with_timers()
        self.assertEqual(self.p.run('stop').returncode, 0)
        self.s.role('primary 2 2026-12-22T01:00:00Z')
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.p.role_now(), ['fenced', '2'])
        self.assertFalse(enabled(self.p, 'orchestra-office-ship.timer'), text(result))
        self.assertTrue(enabled(self.p, 'orchestra-office-drill.timer'), text(result))

    def test_legacy_enabled_timers_without_the_record_follow_the_role(self):
        self.primary_running_with_timers()
        (self.p.base / 'timers').unlink()            # an installation from before  timer on  recorded itself
        result = self.p.run('fence', '5')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse(enabled(self.p, 'orchestra-office-ship.timer'))
        self.assertTrue(enabled(self.p, 'orchestra-office-drill.timer'))

    def test_a_timer_failure_after_the_promotion_is_reported_and_the_take_over_stands(self):
        self.assertEqual(self.s.run('timer', 'on').returncode, 0)
        systemd_flag(self.s, 'enable-fail')
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn('WARNING', text(result))
        self.assertEqual(self.s.role_now(), ['primary', '2'])
        self.assertTrue(self.s.is_running())
        self.assertFalse((self.s.base / 'take-over.journal').exists())

    def test_recover_reconciles_the_timers(self):
        self.assertEqual(self.s.run('timer', 'on').returncode, 0)
        (self.rig.fake / 'restore-hang').write_text('beta\n')
        process = popen(self.s, 'take-over')
        try:
            self.assertTrue(wait_for(self.rig.fake / 'restore-started'))
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        (self.rig.fake / 'restore-hang').unlink()
        # As a crash after the timers moved would leave them: the drill off, the ship on.
        env = machine_env(self.s)
        for words in (['disable', '--now', 'orchestra-office-drill.timer'],
                      ['enable', '--now', 'orchestra-office-ship.timer']):
            subprocess.run(['systemctl', '--user'] + words, env=env, check=True)
        result = self.s.run('recover')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(enabled(self.s, 'orchestra-office-drill.timer'))
        self.assertFalse(enabled(self.s, 'orchestra-office-ship.timer'))

    def test_an_interrupted_warm_up_leaves_no_child_running(self):
        process = popen(self.s, 'take-over')
        runtime = self.s.base / 'runtime'
        try:
            end = time.time() + 60
            while time.time() < end and not run_pids(self.rig, runtime):
                time.sleep(0.1)
            self.assertTrue(run_pids(self.rig, runtime), 'the warm-up never started')
            os.kill(process.pid, signal.SIGTERM)      # the script only, not its process group
            finish(process)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        time.sleep(1)
        self.assertEqual([pid for pid in run_pids(self.rig, runtime) if alive(pid)], [],
                         'the warm-up service outlived the interrupted take-over')
        self.assertFalse((self.s.base / 'runtime.next.json').exists())


class StopEvidenceR3(TwoMachines):
    """Item 4 (C-R2-04): stopped only on positive evidence; the stop signals only this service; one exact reply."""

    def holder(self, root):
        """A process that holds ``root``/office-service.lock, as a supervisor serving that runtime does."""
        code = ('import fcntl, os, sys, time\nfd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n'
                'fcntl.flock(fd, fcntl.LOCK_EX)\nprint("held", flush=True)\ntime.sleep(120)\n')
        process = subprocess.Popen([sys.executable, '-c', code, str(Path(root) / 'office-service.lock')],
                                   stdout=subprocess.PIPE)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        self.assertEqual(process.stdout.readline().strip(), b'held')
        return process

    def test_a_service_serving_the_runtime_without_a_pid_file_is_never_taken_as_stopped(self):
        self.holder(self.p.base / 'runtime')
        result = self.p.run('fence', '5')
        self.assertNotIn(ACK % 5, result.stdout.decode(), text(result))
        self.assertNotEqual(result.returncode, 0)
        answer = self.p.run('role').stdout.decode().strip().splitlines()[-1]
        self.assertNotIn('service=stopped', answer)

    def test_the_stop_never_signals_a_process_that_is_not_this_service(self):
        decoy = subprocess.Popen(['sh', '-c', 'sleep 60', 'x', 'office_service.py', 'run'])
        self.addCleanup(lambda: (decoy.kill(), decoy.wait()))
        (self.p.base / 'service.pid').write_text('%d\n' % decoy.pid)
        self.p.run('stop')
        self.p.run('fence', '5')
        time.sleep(0.5)
        self.assertIsNone(decoy.poll(), 'orc.sh signalled a process that is not the office service')

    def fence_reply(self, reply):
        wrapper = self.rig.top / 'fence-reply.sh'
        wrapper.write_text('case "$1" in fence) sh %s "$@" > /dev/null 2>&1; printf "%%s\\n" %s; exit 0 ;; esac\n'
                           'exec sh %s "$@"\n' % (self.p.here / 'orc.sh', shlex_quote(reply), self.p.here / 'orc.sh'))
        self.s.conf(PEER='primary', PEER_ORC=str(wrapper), HANDOVER='on')
        self.rig.same_name(True)
        self.p.service_running()
        self.assertEqual(self.p.run('ship').returncode, 0)
        (self.p.home / '.fake-systemd-active').unlink()
        self.service_on(self.s)
        return self.s.run('take-over')

    def test_a_fence_reply_with_more_than_the_one_line_is_not_a_fence(self):
        result = self.fence_reply(ACK % 2 + '\nbut the service is still running')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not be fenced', result.stderr.decode())

    def test_a_fence_reply_that_only_contains_the_line_is_not_a_fence(self):
        result = self.fence_reply('NOT ' + ACK % 2)
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not be fenced', result.stderr.decode())


def shlex_quote(value):
    import shlex
    return shlex.quote(value)


class EffectiveUnitR3(TwoMachines):
    """Item 5 (C-R2-05): the LOADED unit runs exactly the gate and exactly the service; the process serves RT."""

    def drop_in(self, text_):
        unit = self.service_on(self.p)
        folder = unit.parent / (unit.name + '.d')
        folder.mkdir()
        (folder / 'override.conf').write_text('[Service]\n' + text_)
        subprocess.run(['systemctl', '--user', 'daemon-reload'], env=machine_env(self.p), check=True)
        return self.p.run('start')

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertFalse(self.p.is_running())

    def test_a_drop_in_that_ignores_a_failed_gate_is_refused(self):
        self.assert_refused(self.drop_in('ExecStartPre=\nExecStartPre=-/bin/sh %s gate\n' % (self.p.here / 'orc.sh')))

    def test_a_drop_in_that_adds_an_argument_to_the_gate_is_refused(self):
        self.assert_refused(self.drop_in('ExecStartPre=\nExecStartPre=/bin/sh %s gate --x\n' % (self.p.here / 'orc.sh')))

    def test_a_drop_in_that_replaces_the_service_command_is_refused(self):
        self.assert_refused(self.drop_in('ExecStart=\nExecStart=/bin/sh -c "exec sleep 60"\n'))


class RunningRuntimeR3(TakeOverBase):
    """Item 5 (C-R2-05): after a take-over the running process is bound to the restored runtime."""

    def test_a_service_that_serves_another_runtime_is_not_taken_as_the_restored_one(self):
        other = self.s.base / 'another-runtime'
        other.mkdir()
        (self.rig.fake / 'start-serves-other-root').write_text(str(other))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('is not the one this take-over restored', result.stderr.decode())
        self.assertFalse(self.s.is_running())


class ExactInventoryR3(ShipRig):
    """Item 6 (C-R2-06): receive refuses odd archive members before it extracts them."""

    bundle = Receive.bundle

    def rewritten(self, stamp, change):
        """The bundle for ``stamp`` with its members passed through ``change(TarInfo) -> TarInfo``."""
        import io
        data = self.bundle(stamp)
        out = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(data)) as source, tarfile.open(fileobj=out, mode='w',
                                                                             format=tarfile.PAX_FORMAT) as target:
            for member in source.getmembers():
                body = source.extractfile(member) if member.isfile() else None
                target.addfile(change(member), body)
        return out.getvalue()

    def test_an_absolute_member_path_is_refused(self):
        stamp = '20261222T120000Z'

        def absolute(member):
            if member.name == stamp + '/backup-status.json':
                member.name = '/' + member.name
            return member
        result = self.s.run('receive', stamp, stdin=self.rewritten(stamp, absolute))
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(self.copies(), [])

    def test_a_hard_link_member_is_refused(self):
        stamp = '20261222T120000Z'

        def linked(src):
            os.link(str(src / 'alpha' / 'native.bin'), str(src / 'alpha' / 'native-again.bin'))
            subprocess.run('find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
                           shell=True, cwd=str(src), check=True)
        result = self.s.run('receive', stamp, stdin=self.bundle(stamp, linked))
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(self.copies(), [])


class PrivateCopyAtUseR3(TakeOverBase):
    """Item 6 (C-R2-06): take-over and the drill copy the chosen tree into a private folder and check it fully."""

    def test_a_file_added_to_the_copy_after_it_was_chosen_stops_the_take_over(self):
        (self.rig.fake / 'run-adds-file').write_text(str(self.s.base / 'copies' / self.stamp))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(self.restores(), [])
        self.assert_left_as_spare()

    def test_an_empty_extra_folder_in_a_copy_is_not_used(self):
        (self.s.base / 'copies' / self.stamp / 'alpha' / 'an-empty-extra-folder').mkdir()
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(self.restores(), [])
        self.assert_left_as_spare()

    def test_a_file_added_to_the_copy_after_the_drill_chose_it_fails_the_drill(self):
        (self.rig.fake / 'run-adds-file').write_text(str(self.s.base / 'copies' / self.stamp))
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('FAILED', read(self.s.base / 'drill.last'))
        self.assertEqual(self.restores(), [])


class WebStateGenerationR3(ShipRig):
    """Item 7 (C-R2-07): the web-state pair is bound to the backup generation by its sha256, and receive checks it."""

    def test_ship_records_the_sha256_of_each_web_state_file_and_the_spare_keeps_it(self):
        import hashlib
        result = self.ship()
        self.assertEqual(result.returncode, 0, text(result))
        copy = self.s.base / 'copies' / self.copies()[-1]
        self.assertTrue((copy / 'orc-ship.json').is_file(), 'ship recorded no web-state hashes')
        record = json.loads((copy / 'orc-ship.json').read_text())
        for name in ('http-state.json', 'http-state.json.records.sqlite3'):
            self.assertEqual(record['web_state'][name]['sha256'], hashlib.sha256((copy / name).read_bytes()).hexdigest())
        self.assertEqual(record['backup_status_sha256'],
                         hashlib.sha256((copy / 'backup-status.json').read_bytes()).hexdigest())

    def test_a_backup_that_replaces_a_web_state_half_during_the_ship_stops_it(self):
        (self.rig.fake / 'backup-during-copy').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(self.copies(), [])

    # r3, after the mutant run: r3-7-generation-unchecked survived, as a later check also stops this ship. The
    # generation check must be the one that stops it, and say why.
    def test_a_backup_during_the_ship_is_named_as_the_reason(self):
        (self.rig.fake / 'backup-during-copy').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('changed while this ship copied it (another backup ran)', text(result))
        self.assertEqual(self.copies(), [])

    def test_receive_refuses_a_web_state_file_that_is_not_the_one_ship_recorded(self):
        stamp = '20261222T120000Z'

        def same_size_other_bytes(src):
            records = src / 'http-state.json.records.sqlite3'
            records.write_bytes(bytes(reversed(records.read_bytes())))
            subprocess.run('find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
                           shell=True, cwd=str(src), check=True)
        result = self.s.run('receive', stamp, stdin=Receive.bundle(self, stamp, same_size_other_bytes))
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(self.copies(), [])


class WebStateAbsentR3(ShipRig):
    """SHOULD 11 (A-R2-02): the test that kills r2-O10-no-web-state-ok. It guards behaviour r2 already had, so it
    passes on r2: a record that says the web state is absent, with the pair listed and present, is not shipped."""

    def test_ship_refuses_a_web_state_recorded_absent_with_its_files(self):
        (self.rig.fake / 'http-absent-with-files').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('records no current web state', text(result))
        self.assertEqual(self.copies(), [])


class QuotingR3(ShipRig):
    """SHOULD 9 (C-R2-09, A-R2-05): an absolute PEER_ORC, checked names in log paths, printf for log lines."""

    def test_a_peer_orc_that_is_not_an_absolute_path_is_refused_before_ssh(self):
        for value in ('orc.sh', '-x/orc.sh', 'relative/orc.sh'):
            with self.subTest(value=value):
                self.p.conf(PEER='spare', PEER_ORC=value)
                result = self.ship()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('absolute', text(result))
                self.assertFalse((self.rig.fake / 'ssh-argv.log').exists(), text(result))

    def test_a_project_name_is_checked_before_it_names_a_log_file(self):
        for command in ('project', 'finish', 'unstick'):
            with self.subTest(command=command):
                result = self.p.run(command, '../escape')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('is not a project name', text(result))
                self.assertFalse(any(' ../escape' in line for line in self.rig.calls()))

    def test_a_reason_with_backslash_escapes_stays_one_log_line(self):
        self.p.service_running()
        (self.p.home / '.fake-systemd-active').unlink()
        self.p.run('start', '--spare-is-stopped', r'disk\nswap\c and more')
        lines = (self.p.base / 'logs' / 'role.log').read_text().splitlines()
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ', lines)
        self.assertTrue(any(r'disk\nswap\c and more' in line for line in lines), lines)


class RetainedFilesR3(TakeOverBase):
    """SHOULD 10 (C-R2-10): every file a refusal keeps is named; recover handles runtime.next.json."""

    def test_recover_removes_a_left_over_warm_up_config_and_says_so(self):
        (self.rig.fake / 'restore-hang').write_text('beta\n')
        process = popen(self.s, 'take-over')
        try:
            self.assertTrue(wait_for(self.rig.fake / 'restore-started'))
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        (self.rig.fake / 'restore-hang').unlink()
        (self.s.base / 'runtime.next.json').write_text('{"left": "by a warm-up that was cut off"}')
        result = self.s.run('recover')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse((self.s.base / 'runtime.next.json').exists())
        self.assertIn('runtime.next.json', text(result))


class RetainedPartialR3(ShipRig):
    """SHOULD 10 (C-R2-10): a refused receive that cannot remove its partial copy names it."""

    @unittest.skipIf(root_here(), 'root removes a read-only folder anyway')
    def test_a_refused_receive_names_a_partial_copy_it_could_not_remove(self):
        import io
        stamp = '20261222T120000Z'
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w', format=tarfile.PAX_FORMAT) as tar:
            for name, kind in ((stamp, tarfile.DIRTYPE), (stamp + '/stuck', tarfile.DIRTYPE),
                               (stamp + '/stuck/file', tarfile.REGTYPE)):
                info = tarfile.TarInfo(name)
                info.type = kind
                info.mode = 0o500 if name.endswith('stuck') else (0o700 if kind == tarfile.DIRTYPE else 0o600)
                tar.addfile(info, io.BytesIO(b'') if kind == tarfile.REGTYPE else None)
        part = self.s.base / 'copies' / 'incoming' / (stamp + '.partial')

        def unstick():
            for folder in part.rglob('*'):
                if folder.is_dir():
                    folder.chmod(0o700)
        self.addCleanup(unstick)
        result = self.s.run('receive', stamp, stdin=out.getvalue())
        self.assertNotEqual(result.returncode, 0)
        if part.exists():
            self.assertIn(str(part), result.stderr.decode())
            self.assertIn('kept', result.stderr.decode())
        self.assertNotIn('Nothing was', result.stderr.decode())
        self.assertEqual(self.copies(), [])



class AdmissionRecordR3(TwoMachines):
    """Item 1, the gate approach chosen in r3: start makes the admission under the lock and leaves the gate a
    one-use record (gate.admit). Guards for that record; r2 had no such record, so these cannot fail there."""

    def test_a_left_over_admission_record_never_authorises_a_later_boot(self):
        self.service_on(self.p)
        self.unreachable(self.s)
        (self.p.base / 'gate.admit').write_text('%d 1\n' % os.getpid())
        self.boot(self.p)
        self.assertFalse(self.p.is_running(), 'a left-over admission record authorised an unattended boot')

    def test_the_admission_record_is_used_up_by_the_start(self):
        self.service_on(self.p)
        result = self.p.run('start', '--spare-is-stopped', 'spare off for a disk swap')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(sorted(n for n in os.listdir(str(self.p.base)) if n.startswith('gate.admit')), [])

    # r3, after the mutant run: r2-O7-override-kept survived, as the gate uses the record up. Here systemd refuses
    # before the gate runs: the start must still remove its record.
    def test_a_start_that_systemd_refuses_leaves_no_admission_record(self):
        self.service_on(self.p)
        (self.rig.fake / 'start-fail-before-pre').write_text('')
        result = self.p.run('start', '--spare-is-stopped', 'spare off for a disk swap')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(sorted(n for n in os.listdir(str(self.p.base)) if n.startswith('gate.admit')), [])


class RuntimeKeptR3(TakeOverBase):
    """r3, after the mutant run: takeover-runtime-dropped survived (the r1 check only counted the folder). The spare's
    own runtime is kept whole under its new name."""

    def test_the_spares_own_runtime_is_kept_whole_under_its_new_name(self):
        own = self.s.base / 'runtime' / 'projects' / 'spare-own'
        own.mkdir(parents=True, exist_ok=True)
        (own / 'note').write_text('the spare kept this')
        before = tree(self.s.base / 'runtime')
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        kept = [p for p in self.s.base.iterdir() if p.name.startswith('runtime.spare-')]
        self.assertEqual(len(kept), 1, kept)
        self.assertEqual(tree(kept[0]), before)
        self.assertEqual(read(kept[0] / 'projects' / 'spare-own' / 'note'), 'the spare kept this')


# ---------------------------------------------------------------------------------------------------
# kittrial-kmzx r4 (ADDENDUM-office2m-r4-1): A-R3-01 to A-R3-04.
# ---------------------------------------------------------------------------------------------------

WEB_MAX = 1024 * 1024 * 1024     # the bound orc.sh states for each web-state file and the completeness record


class LargeWebStateR4(ShipRig):
    """A-R3-01 (MUST 7): web-snapshot reads each file to its end (no 64 KiB cut) under a stated bound, and refuses a
    file over the bound by name; it never measures part of a file."""

    def test_a_records_file_of_one_mib_ships_and_its_whole_sha256_is_recorded(self):
        import hashlib
        (self.rig.fake / 'records-bytes').write_text(str(1024 * 1024))
        result = self.ship()
        self.assertEqual(result.returncode, 0, text(result))
        copy = self.s.base / 'copies' / self.copies()[-1]
        records = copy / 'http-state.json.records.sqlite3'
        self.assertEqual(records.stat().st_size, 1024 * 1024)
        entry = json.loads((copy / 'orc-ship.json').read_text())['web_state']['http-state.json.records.sqlite3']
        self.assertEqual(entry, {'bytes': 1024 * 1024, 'sha256': hashlib.sha256(records.read_bytes()).hexdigest()})

    def test_a_change_past_the_first_64_kib_during_the_ship_stops_it_and_is_named(self):
        (self.rig.fake / 'records-bytes').write_text(str(1024 * 1024))
        (self.rig.fake / 'backup-during-copy-tail').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('changed while this ship copied it (another backup ran)', text(result))
        self.assertEqual(self.copies(), [])

    def test_a_records_file_over_the_bound_is_refused_by_name_and_nothing_is_shipped(self):
        (self.rig.fake / 'records-bytes').write_text(str(WEB_MAX + 1))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('http-state.json.records.sqlite3 is larger than %d bytes' % WEB_MAX, text(result))
        self.assertIn('NOT SHIPPED', text(result))
        self.assertEqual(self.copies(), [])


class StartHold:
    """The next fake ``systemctl start`` waits before its ExecStartPre until ``release``: the orc.sh start that asked
    holds orc.lock, and the admission record it wrote (gate.admit) is there."""

    def __init__(self, rig):
        self.fifo = rig.fake / 'start-hold'
        self.held = rig.fake / 'start-held'
        os.mkfifo(str(self.fifo))

    def wait(self):
        return wait_for(self.held, 60)

    def release(self):
        for name in os.listdir(str(self.fifo.parent)):
            if name.startswith('start-hold.'):
                try:
                    fd = os.open(str(self.fifo.parent / name), os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    continue
                os.close(fd)


# kittrial-kmzx r4b C-OM4-01: put before the text of HELPER_PY in the same -c program: os.fstat reports another owner
# for one file (matched by device and inode) and is unchanged for every other file.
OTHER_OWNER_PRELUDE = """import os as _o
_real = _o.fstat
_want = _o.lstat(%r)
def _fstat(fd):
    st = _real(fd)
    if (st.st_dev, st.st_ino) != (_want.st_dev, _want.st_ino):
        return st
    v = list(st)
    v[4] = st.st_uid + 1
    return _o.stat_result(v)
_o.fstat = _fstat
"""


def helper_text(script):
    """The Python program orc.sh keeps in HELPER_PY='...' (it has no single quote, so the shell changes nothing)."""
    whole = Path(script).read_text()
    start = whole.index("\nHELPER_PY='") + len("\nHELPER_PY='")
    return whole[start:whole.index("'", start)]


def give_to_another_user(path):
    """Try to make ``path`` owned by a user id that is not this process's; returns whether it is now. As root: chown.
    Otherwise through a user namespace that maps one of this user's subordinate ids (newuidmap, newgidmap,
    /etc/subuid). Many hosts allow neither (CI 51831114490): then the answer is False, never a skip."""
    if root_here():
        try:
            os.chown(str(path), 65534, 65534)
        except OSError:                          # root without CAP_CHOWN (a container)
            pass
        return os.stat(str(path)).st_uid != os.getuid()
    import pwd
    try:
        me = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:                             # a user id without a passwd entry
        me = str(os.getuid())

    def first_sub(table, uid):
        try:
            for line in Path(table).read_text().splitlines():
                parts = line.split(':')
                if len(parts) == 3 and parts[0] in (me, str(uid)):
                    return int(parts[1])
        except OSError:
            return None
        return None
    subuid, subgid = first_sub('/etc/subuid', os.getuid()), first_sub('/etc/subgid', os.getgid())
    tools = [shutil.which(t) for t in ('unshare', 'newuidmap', 'newgidmap')]
    if subuid is None or subgid is None or not all(tools):
        return False
    child = subprocess.Popen([tools[0], '-U', 'sh', '-c', 'read go; chown 1:1 "$1"', 'sh', str(path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        own = os.readlink('/proc/self/ns/user')
        end = time.time() + 10
        while time.time() < end and child.poll() is None:
            try:
                if os.readlink('/proc/%d/ns/user' % child.pid) != own:
                    break
            except OSError:
                pass
            time.sleep(0.05)
        for tool, mine, sub in ((tools[1], os.getuid(), subuid), (tools[2], os.getgid(), subgid)):
            subprocess.run([tool, str(child.pid), '0', str(mine), '1', '1', str(sub), '1'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child.communicate(b'go\n', timeout=30)
    except subprocess.TimeoutExpired:
        pass
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    return os.stat(str(path)).st_uid != os.getuid()


def processes():
    """(pid, parent, process group, argv) of every process that can be read now."""
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open('/proc/%s/stat' % name) as handle:
                fields = handle.read().rsplit(')', 1)[1].split()
            with open('/proc/%s/cmdline' % name, 'rb') as handle:
                argv = handle.read().decode(errors='replace').split('\0')[:-1]
        except OSError:
            continue
        yield int(name), int(fields[1]), int(fields[2]), argv


def stopped(pid):
    """Whether the process ``pid`` is stopped by a signal now (its state is T)."""
    try:
        with open('/proc/%d/stat' % pid) as handle:
            return handle.read().rsplit(')', 1)[1].split()[0] == 'T'
    except OSError:
        return False


def waits_in_child_stop(pid):
    """Whether the orc.sh ``pid`` is in child_stop now: its  sleep 0.1  runs. Only the children of that shell are read:
    on a busy machine a walk over all of /proc takes longer than that sleep lives, and misses it."""
    try:
        with open('/proc/%d/task/%d/children' % (pid, pid)) as handle:
            children = handle.read().split()
    except OSError:
        return False
    for child in children:
        try:
            with open('/proc/%s/cmdline' % child, 'rb') as handle:
                if handle.read() == b'sleep\x000.1\x00':
                    return True
        except OSError:
            continue
    return False


def waits_for_the_lock(process):
    """Whether the orc.sh ``process`` (a group of its own) waits for orc.lock now: its  flock -w SECONDS 9  runs."""
    return any(group == process.pid and argv[:2] == ['flock', '-w'] and argv[3:] == ['9']
               for _, _, group, argv in processes())


def until(check, seconds=60):
    """Whether ``check()`` becomes true within ``seconds``."""
    end = time.time() + seconds
    while True:
        if check():
            return True
        if time.time() > end:
            return False
        time.sleep(0.1)


class AdmissionRecord:
    """An admission record planted in gate.admit (``self.ga``) while an orc.sh command holds orc.lock, and a gate run
    against it. ``self.others``: processes the test ends."""

    def plant(self, line):
        for name in os.listdir(str(self.p.base)):
            if name.startswith('gate.admit'):
                os.unlink(str(self.p.base / name))
        self.ga.write_text(line)

    def records(self):
        return sorted(n for n in os.listdir(str(self.p.base)) if n.startswith('gate.admit'))

    def gate_waits(self, why, logged=True):
        """A gate run now must not be admitted by the record. kittrial-kmzx r4c A-R4-03: positive evidence, never "it
        still runs after 2 seconds": the record is gone, role.log says that it does not count, and the gate itself
        waits for orc.lock. ``logged`` False: there is no such line to wait for (no record is left to refuse, or one
        that names the right start at another epoch, which the gate drops without a line)."""
        role_log = self.p.base / 'logs' / 'role.log'
        said = 'an admission record was there, but it does not count'
        before = read(role_log).count(said)
        gate = popen(self.p, 'gate')
        self.others.append(gate)

        def refused():
            return not self.records() and waits_for_the_lock(gate) \
                and (not logged or read(role_log).count(said) > before)
        until(lambda: gate.poll() is not None or refused())
        if gate.poll() is not None:
            rc, out, err = finish(gate)
            self.fail('%s: the gate ended (rc=%s) while orc.lock was held: %s' % (why, rc, out + err))
        self.assertTrue(refused(), '%s: no evidence that the gate refused the record: records %s, role.log %r'
                        % (why, self.records(), read(role_log)[-400:]))
        os.killpg(gate.pid, signal.SIGKILL)
        finish(gate, 10)


class AdmissionBindingR4(AdmissionRecord, TwoMachines):
    """A-R3-02 (MUST 1, security) and A-R3-03 M1, M2a, M2b: the admission record counts only for the pid that holds
    orc.lock itself, once, at the marker's epoch, in a BASE and a record of the service user that no one else can
    write. Each test holds a real managed  orc.sh start  inside systemctl start (after it wrote gate.admit, before
    its ExecStartPre), runs a gate of its own against the record, then lets the start finish."""

    def setUp(self):
        super().setUp()
        self.service_on(self.p)
        self.hold = StartHold(self.rig)
        self.others = []
        self.start = popen(self.p, 'start')
        self.assertTrue(self.hold.wait(), 'the start never reached systemctl start')
        self.ga = self.p.base / 'gate.admit'
        self.apid = int(self.ga.read_text().split()[0])

    def tearDown(self):
        try:
            self.finish_start()
        finally:
            super().tearDown()

    def finish_start(self):
        for other in self.others:
            if other.poll() is None:
                os.killpg(other.pid, signal.SIGKILL)
            other.communicate(timeout=10)
        # The record as the start wrote it, so the start's own gate (systemd's ExecStartPre) is admitted.
        os.chmod(str(self.p.base), 0o700)
        for name in os.listdir(str(self.p.base)):
            if name.startswith('gate.admit'):
                os.unlink(str(self.p.base / name))
        self.ga.write_text('%d 1\n' % self.apid)
        self.hold.release()
        finish(self.start)

    def test_the_record_of_the_start_that_holds_the_lock_admits_once(self):
        # M1: the record is taken by one rename; a second gate finds nothing and waits for the lock.
        rc, out, err = finish(popen(self.p, 'gate'), 30)
        self.assertEqual(rc, 0, out + err)
        self.assertIn('gate: admitted by  orc.sh start  (pid %d)' % self.apid, out + err)
        self.assertEqual(sorted(n for n in os.listdir(str(self.p.base)) if n.startswith('gate.admit')), [])
        self.gate_waits('a second gate after the record was used', logged=False)

    def test_a_record_naming_a_waiting_start_that_does_not_hold_the_lock_is_refused(self):
        # M2a and the agy probe 3b: a second  orc.sh start  waits for orc.lock; a record naming it must not count.
        waiting = popen(self.p, 'start')
        self.others.append(waiting)
        self.assertTrue(until(lambda: waits_for_the_lock(waiting)), 'the second start did not wait for the lock')
        self.plant('%d 1\n' % waiting.pid)
        self.gate_waits('a record naming a start that waits for the lock')

    def test_a_record_naming_a_process_that_only_looks_like_a_start_is_refused(self):
        # agy probe 3c: a process whose argv is  <cat> orc.sh start  holds no lock.
        fifo = self.rig.top / 'start'
        os.mkfifo(str(fifo))
        cat = subprocess.Popen(['cat', str(self.p.here / 'orc.sh'), 'start'], cwd=str(self.rig.top),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.others.append(cat)
        self.plant('%d 1\n' % cat.pid)
        self.gate_waits('a record naming a process that is not the start holding the lock')

    def test_a_record_at_another_epoch_than_the_marker_is_refused(self):
        # M2b: the right pid (the start holding the lock), the wrong epoch.
        self.plant('%d 2\n' % self.apid)
        self.gate_waits('a record at epoch 2 while the marker says epoch 1', logged=False)

    def helper_admit(self, prelude=''):
        """(exit code, output) of the real  helper admit  of the orc.sh under test on gate.admit, after ``prelude``."""
        orc = self.p.here / 'orc.sh'
        done = subprocess.run([sys.executable, '-I', '-c', prelude + helper_text(orc), 'admit', str(self.ga),
                               str(self.p.base / 'orc.lock'), str(orc)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return done.returncode, done.stdout.decode(errors='replace')

    def test_a_record_owned_by_another_user_is_refused(self):
        # kittrial-kmzx r4b C-OM4-01: the owner rule is checked on every host, without privileges and without a skip.
        # The control: this very record, of this user, is admitted, so the refusal below is for its owner alone.
        self.plant('%d 1\n' % self.apid)
        os.chmod(str(self.ga), 0o644)
        self.assertEqual(self.helper_admit(), (0, '%d 1\n' % self.apid))
        rc, out = self.helper_admit(OTHER_OWNER_PRELUDE % str(self.ga))
        self.assertEqual(rc, 1, 'a record owned by another user was admitted: %s' % out)
        self.assertIn('not a regular file of this user (owner %d)' % (os.geteuid() + 1), out)
        # In addition, where the host lets this user really change the owner: the whole gate. Where it does not, the
        # test ends here without a skip: the stand-in above has already checked the rule.
        if give_to_another_user(self.ga):
            self.gate_waits('a record owned by another user')

    def test_a_base_folder_writable_by_its_group_is_refused(self):
        os.chmod(str(self.p.base), 0o770)
        self.gate_waits('a BASE writable by its group')


class UnmanagedStartHoldsTheLockR4(TwoMachines):
    """A-R3-04 (MUST 1): a background (unmanaged) start keeps orc.lock until its child holds office-service.lock (or
    has visibly failed), so a fence or a second start in that window waits and then sees the service."""

    def setUp(self):
        super().setUp()
        (self.rig.fake / 'slow-exec').write_text('3')

    def start_in_the_window(self):
        start = popen(self.p, 'start')
        self.assertTrue(wait_for(self.rig.fake / 'slow-exec-started', 60), 'the service child never started')
        return start

    def test_a_fence_in_the_window_waits_and_stops_the_service(self):
        start = self.start_in_the_window()
        fence = popen(self.p, 'fence', '2')
        time.sleep(1)
        fence_waited = fence.poll() is None
        rc, out, err = finish(fence)
        start_rc, start_out, start_err = finish(start)
        self.assertTrue(fence_waited, 'the fence did not wait for the start that is starting its child: %s' % (out + err))
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.strip().splitlines()[-1:], [ACK % 2], out + err)
        self.assertEqual(self.p.role_now(), ['fenced', '2'])
        time.sleep(4)          # past the child's slow exec: nothing may come up on the fenced machine
        self.assertFalse(serving(self.p.base / 'runtime'),
                         'a fenced machine serves its runtime: %s' % (start_out + start_err))

    def test_a_second_start_in_the_window_is_refused_as_already_running(self):
        start = self.start_in_the_window()
        second = popen(self.p, 'start')
        rc, out, err = finish(second)
        finish(start)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn('already running', out + err)
        self.assertEqual(len(run_pids(self.rig, self.p.base / 'runtime')), 1, read(self.rig.fake / 'run-pids'))


class AdmissionOfAStartOnlyR4c(AdmissionRecord, TwoMachines):
    """A-R4-03 (R4-N3) and A-R4-02: the record counts for an  orc.sh start  only, and a start removes a stale one."""

    def setUp(self):
        super().setUp()
        self.service_on(self.p)
        self.ga = self.p.base / 'gate.admit'
        self.others = []
        self.hold = Hold(self.rig)

    def tearDown(self):
        for other in self.others:
            if other.poll() is None:
                os.killpg(other.pid, signal.SIGKILL)
            other.communicate(timeout=10)
        super().tearDown()

    def test_a_record_naming_a_ship_that_holds_the_lock_is_refused(self):
        ship = popen(self.p, 'ship')
        self.others.append(ship)
        self.assertTrue(self.hold.wait(), 'the ship never asked the other machine for its role')
        self.plant('%d 1\n' % ship.pid)
        self.gate_waits('a record naming orc.sh ship, which holds orc.lock')
        self.assertIn('pid %d is not an  orc.sh start' % ship.pid, read(self.p.base / 'logs' / 'role.log'))

    def test_a_start_removes_a_stale_record_before_its_own_admission(self):
        # The pid of the stale record is the pid of the new start (a reused pid): the shell writes its own pid into the
        # record and becomes that start. While it still asks the other machine, no gate may be admitted by the record.
        start = subprocess.Popen([SH, '-c', 'printf "%s 1\\n" "$$" > "$1"; exec "$2" "$3" start', 'sh', str(self.ga),
                                  SH, str(self.p.here / 'orc.sh')], cwd=str(self.p.here), env=machine_env(self.p),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True)
        self.others.append(start)
        self.assertTrue(self.hold.wait(), 'the start never asked the other machine for its role')
        self.assertEqual(self.records(), [], 'a stale admission record is still there while the start is not admitted')
        self.gate_waits('a stale record with the pid of the new start', logged=False)


class SlowChild:
    """A background start whose service child waits before it becomes the service (fake python3.12, slow-exec). It is
    held until the test lets it go, not for a time: on a loaded machine a child that is slow for some seconds is the
    service before the command under test looks, and then code that takes the child for stopped passes too."""
    SLOW = 300

    def slow(self, machine):
        self.machine = machine
        self.started = self.rig.fake / 'slow-exec-started'
        (self.rig.fake / 'slow-exec').write_text(str(self.SLOW))

    def child(self):
        """The pid of the service child, once it exists and service.pid names it."""
        self.assertTrue(wait_for(self.started, 90), 'the service child never started')
        pid = int(self.started.read_text().split()[0])
        self.addCleanup(self.end, pid)
        self.assertTrue(until(lambda: read(self.machine.base / 'service.pid').strip() == str(pid), 10),
                        'service.pid does not name the child %d' % pid)
        return pid

    def release(self):
        """The child stops waiting and becomes the service (if it still lives)."""
        try:
            (self.rig.fake / 'slow-exec').unlink()
        except FileNotFoundError:
            pass

    def finish_waiting(self, process):
        """finish() of a command that may have to wait for the child: the child is let go only once the command waits
        for it (a  sleep 1  of an orc.sh in its process group). A command that does not wait ends with the child held."""
        def waits():
            found = list(processes())
            scripts = {pid for pid, _, _, argv in found if str(self.machine.here / 'orc.sh') in argv}
            return any(group == process.pid and parent in scripts and argv == ['sleep', '1']
                       for _, parent, group, argv in found)
        until(lambda: process.poll() is not None or waits(), 120)
        if process.poll() is None:
            self.release()
        return finish(process)

    @staticmethod
    def end(pid):
        """At the end of a test that failed: its child does not outlive it (its argv is checked first)."""
        for found, _, _, argv in processes():
            if found == pid and any(word.endswith('/office_service.py') for word in argv):
                os.kill(pid, signal.SIGKILL)

    def assert_gone(self, pid, why):
        """The command that ended, stopped or fenced has returned: the child is gone now (so it cannot come up later)
        and nothing serves the runtime. Before that, the child of a killed start may have become the service for a
        moment: that is how the stop names it."""
        root = self.machine.base / 'runtime'
        if alive(pid):
            self.release()
            until(lambda: not alive(pid) or pid in run_pids(self.rig, root), 30)
            self.fail('%s: the child still lived afterwards (and served: %s)' % (why, pid in run_pids(self.rig, root)))
        self.assertFalse(serving(root), '%s: the runtime is served' % why)

    def child_lock_held(self):
        lock = self.machine.base / 'child.lock'
        return lock.is_file() and subprocess.run(['flock', '-n', '-s', '-E', '75', str(lock), 'true']).returncode == 75


class InterruptedStartR4c(SlowChild, TwoMachines):
    """A-R4-01 (MUST 1): a background start that ends before its child is the service never leaves a child that a later
    command takes for stopped: start ends it on INT, TERM and HUP, and the child holds child.lock all its life."""

    def setUp(self):
        super().setUp()
        self.slow(self.p)

    def interrupted(self, sig, group=False):
        start = popen(self.p, 'start')
        pid = self.child()
        (os.killpg if group else os.kill)(start.pid, sig)
        return start, pid

    def fence_after(self, sig, group=False):
        start, pid = self.interrupted(sig, group)
        rc, out, err = self.finish_waiting(popen(self.p, 'fence', '2'))
        lived = alive(pid)
        why = '%s, then a fence' % sig.name
        self.assertFalse(ACK % 2 in out and lived, '%s: it said confirmed while the child lived' % why)
        self.assert_gone(pid, why)
        self.assertEqual((rc, out.strip().splitlines()[-1:]), (0, [ACK % 2]), out + err)
        self.assertEqual(self.p.role_now(), ['fenced', '2'])
        finish(start)

    def test_a_fence_after_term(self):
        self.fence_after(signal.SIGTERM)

    def test_a_fence_after_int_to_the_group(self):
        self.fence_after(signal.SIGINT, group=True)

    def test_a_fence_after_kill(self):
        self.fence_after(signal.SIGKILL)

    def ends_its_child(self, sig, group):
        start, pid = self.interrupted(sig, group)
        rc, out, err = finish(start)
        self.assertFalse(alive(pid), '%s: the start ended (rc=%s) and left its child' % (sig.name, rc))
        self.assertEqual(rc, 1, out + err)
        self.assertNotIn('STARTED', out)
        self.assert_gone(pid, sig.name)
        self.assertTrue(until(lambda: not self.child_lock_held(), 30), 'child.lock is still held')
        self.assertIn('service=stopped', text(self.p.run('role')))

    def test_a_start_that_gets_term_ends_its_child_and_exits_1(self):
        self.ends_its_child(signal.SIGTERM, False)

    def test_a_start_that_gets_int_with_its_group_ends_its_child_and_exits_1(self):
        self.ends_its_child(signal.SIGINT, True)

    def test_a_start_that_gets_hup_with_its_group_ends_its_child_and_exits_1(self):
        self.ends_its_child(signal.SIGHUP, True)

    def test_when_only_the_child_is_left_it_counts_as_running_and_stop_ends_it(self):
        start, pid = self.interrupted(signal.SIGKILL)
        finish(start)
        role = text(self.p.run('role'))
        self.assertTrue(alive(pid) and not run_pids(self.rig, self.p.base / 'runtime'), 'the child was not held')
        self.assertIn('service=running', role)
        second = self.p.run('start')
        self.assertNotEqual(second.returncode, 0, text(second))
        self.assertIn('already running', text(second))
        rc, out, err = self.finish_waiting(popen(self.p, 'stop'))
        self.assertFalse(alive(pid), 'stop left the child: %s' % (out + err))
        self.assertEqual(rc, 0, out + err)
        self.assertIn('STOPPED', out + err)
        self.assert_gone(pid, 'stop')

    def test_service_pid_names_the_child_before_the_child_does_anything_else(self):
        # A start killed right after it made the child still leaves a child that a stop or a fence can name.
        start = popen(self.p, 'start')
        self.child()
        pid, _, named = self.started.read_text().strip().partition(' ')
        self.release()
        finish(start)
        self.assertEqual(named, pid, 'service.pid did not name the child when the child began')


class ChildUpR4c(SlowChild, TwoMachines):
    """A-R4-03 (R4-N7, R4-N8): child_up waits for the runtime lock itself, and a child slower than its bound is ended."""

    def setUp(self):
        super().setUp()
        self.machine = self.p

    def test_orc_lock_is_held_until_the_child_holds_the_runtime_lock(self):
        # The child is the service by its argv, and takes office-service.lock only seconds later.
        (self.rig.fake / 'slow-lock').write_text('5')
        start = popen(self.p, 'start')
        self.assertTrue(wait_for(self.rig.fake / 'slow-lock-started', 90), 'the service child never started')
        ended = self.rig.fake / 'slow-lock-ended'
        free_early = False
        while not ended.exists() and not free_early:
            free = subprocess.run(['flock', '-n', str(self.p.base / 'orc.lock'), 'true']).returncode == 0
            free_early = free and not ended.exists()
            time.sleep(0.1)
        rc, out, err = finish(start)
        self.p.run('stop')
        self.assertFalse(free_early, 'the start gave orc.lock back before its child held office-service.lock')
        self.assertEqual(rc, 0, out + err)

    def test_a_child_slower_than_the_bound_is_ended_and_the_start_fails(self):
        script = self.p.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('\nCHILD_UP_SECONDS=30\n'), 1)
        script.write_text(whole.replace('\nCHILD_UP_SECONDS=30\n', '\nCHILD_UP_SECONDS=1\n'))
        self.slow(self.p)
        start = popen(self.p, 'start')
        pid = self.child()
        rc, out, err = finish(start)
        self.assertFalse(alive(pid), 'the start ended and left the slow child: %s' % (out + err))
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn('did not take %s/office-service.lock within 1 seconds, so it was stopped' % (self.p.base / 'runtime'), err)
        self.assert_gone(pid, 'a child slower than the bound')


class ChildLockFileR4c(TwoMachines):
    """child.lock itself: a link is refused, and a command that only looks never makes another see a service."""

    def setUp(self):
        super().setUp()
        self.lock = self.p.base / 'child.lock'

    def test_a_link_at_child_lock_is_refused(self):
        target = self.rig.top / 'elsewhere'
        for there in (True, False):
            if there:
                target.write_text('')
            else:
                target.unlink()
            os.symlink(str(target), str(self.lock))
            result = self.p.run('start')
            self.assertNotEqual(result.returncode, 0, text(result))
            self.assertIn('child.lock is a symbolic link: refused', text(result))
            self.assertEqual(target.exists(), there, 'the link was followed')
            self.assertEqual(run_pids(self.rig, self.p.base / 'runtime'), [])
            self.assertNotIn('service=stopped', text(self.p.run('role')))
            self.lock.unlink()

    def looking(self, seconds):
        """Another command looks at child.lock (a shared lock, as svc_state takes it for a moment)."""
        look = subprocess.Popen(['flock', '-s', str(self.lock), 'sh', '-c', 'echo held; exec sleep %s' % seconds],
                                stdout=subprocess.PIPE)
        self.addCleanup(lambda: (look.kill(), look.communicate()))
        self.assertEqual(look.stdout.readline().strip(), b'held')
        return look

    def test_a_command_that_looks_is_not_a_service_and_does_not_fail_a_start(self):
        hold = Hold(self.rig)
        start = popen(self.p, 'start')
        self.assertTrue(hold.wait(), 'the start never asked the other machine for its role')
        self.looking(1)
        self.assertIn('service=stopped', text(self.p.run('role')))
        self.looking(1)
        hold.release()
        rc, out, err = finish(start)
        self.p.run('stop')
        self.assertEqual(rc, 0, out + err)
        self.assertIn('STARTED', out)


class InterruptedTakeOverStartR4c(SlowChild, TakeOverBase):
    """A-R4-01: the start that take-over runs itself, on a spare without systemd, is interrupted: the rollback (or
    recover) never takes the child for stopped, and nothing serves on the spare afterwards."""

    def setUp(self):
        super().setUp()
        (self.s.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service').unlink()
        write_exec(self.rig.bin / 'loginctl', '#!/bin/sh\necho Linger=no\n')
        self.slow(self.s)

    def in_its_start(self):
        """(take-over, the pid of its own  orc.sh start, the pid of the service child)."""
        take = popen(self.s, 'take-over')
        pid = self.child()
        nested = [p for p, parent, _, argv in processes()
                  if parent == take.pid and argv[1:] == [str(self.s.here / 'orc.sh'), 'start']]
        self.assertEqual(len(nested), 1, nested)
        return take, nested[0], pid

    def rolled_back(self, take, pid):
        rc, out, err = self.finish_waiting(take)
        self.assertFalse(alive(pid) and 'stopped (confirmed)' in err, 'the rollback said confirmed while the child lived')
        self.assert_gone(pid, 'an interrupted take-over')
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn('TAKE-OVER FAILED', err)
        self.assert_left_as_spare(epoch='2')

    def test_term_to_the_start_of_a_take_over(self):
        take, nested, pid = self.in_its_start()
        os.kill(nested, signal.SIGTERM)
        self.rolled_back(take, pid)

    def test_kill_to_the_start_of_a_take_over(self):
        take, nested, pid = self.in_its_start()
        os.kill(nested, signal.SIGKILL)
        self.rolled_back(take, pid)

    def test_int_to_the_whole_take_over(self):
        take, nested, pid = self.in_its_start()
        os.killpg(take.pid, signal.SIGINT)
        self.rolled_back(take, pid)

    def test_recover_moves_nothing_while_only_the_child_of_a_killed_take_over_lives(self):
        take, nested, pid = self.in_its_start()
        os.kill(take.pid, signal.SIGKILL)
        os.kill(nested, signal.SIGKILL)
        finish(take)
        before = (self.s.base / 'runtime').stat().st_ino
        recover = self.s.run('recover')
        self.assertEqual((self.s.base / 'runtime').stat().st_ino, before, 'recover moved the runtime under a live child')
        self.assertNotEqual(recover.returncode, 0, text(recover))
        self.assertIn('Nothing was changed', text(recover))
        self.assertTrue((self.s.base / 'take-over.journal').exists())
        rc, out, err = self.finish_waiting(popen(self.s, 'stop'))
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(alive(pid), 'stop left the child')
        recover = self.s.run('recover')
        self.assertEqual(recover.returncode, 0, text(recover))
        self.assert_gone(pid, 'recover')
        self.assertEqual(self.s.role_now(), ['spare', '2'])


# ---------------------------------------------------------------------------------------------------
# kittrial-f3bu: a take-over (or a drill) that ends during its warm-up.
# ---------------------------------------------------------------------------------------------------


class SlowWarmUp(SlowChild):
    """The warm-up child waits before it becomes the service, until the test lets it go (SlowChild), and only that child:
    the fake python3.12 of ``machine`` is changed so that slow-exec holds a run with ``settings`` in its arguments."""

    def slow_warm_up(self, machine, settings='runtime.next.json'):
        wrapper = machine.base / 'install' / 'current' / 'python-runtime' / 'python' / 'bin' / 'python3.12'
        whole = wrapper.read_text()
        others = '*runtime.next.json*|*drill.json*) ;; *)\n'
        self.assertEqual(whole.count(others), 1)
        wrapper.write_text(whole.replace(others, '*%s*)\n' % settings))
        self.slow(machine)

    def warm_child(self):
        """The pid of the warm-up child, once it exists. It is held: it is not the service yet."""
        self.assertTrue(wait_for(self.started, 90), 'the warm-up child never started')
        pid = int(self.started.read_text().split()[0])
        self.addCleanup(self.end, pid)
        self.assertTrue(alive(pid))
        return pid

    def signal_at_the_fork(self, machine, name):
        """orc.sh sends itself ``name`` right after it made the warm-up child, before it knows the child's pid."""
        script = machine.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('\n  WPID=$!; wok=no; wi=0\n'), 1)
        script.write_text(whole.replace('\n  WPID=$!; wok=no; wi=0\n', '\n  kill -%s $$; WPID=$!; wok=no; wi=0\n' % name))

    def bound(self, machine, seconds):
        script = machine.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('\nCHILD_UP_SECONDS=30\n'), 1)
        script.write_text(whole.replace('\nCHILD_UP_SECONDS=30\n', '\nCHILD_UP_SECONDS=%d\n' % seconds))

    def children(self, words):
        """The pids of the office service runs with ``words`` in their arguments, on this rig's machines only."""
        return [pid for pid, _, _, argv in processes()
                if 'run' in argv and any(word.endswith('/office_service.py') for word in argv)
                and any(words in word for word in argv) and any(str(self.rig.top) in word for word in argv)]


class KilledWarmUpF3bu(SlowWarmUp, TakeOverBase):
    """Properties 1 and 2: take-over is KILLed in its warm-up. No command says stopped or confirmed while the child
    lives, and recover, stop and fence each end it. Here the spare runs under systemd, which does not know the child."""

    def setUp(self):
        super().setUp()
        self.runtime = self.s.base / 'runtime'

    def killed(self):
        """A take-over KILLed while its warm-up child is held; the pid of that child."""
        self.slow_warm_up(self.s)
        take = popen(self.s, 'take-over')
        pid = self.warm_child()
        os.kill(take.pid, signal.SIGKILL)
        take.communicate(timeout=60)
        self.assertTrue(alive(pid), 'the child ended with its take-over: nothing is tested')
        return pid

    def killed_while_it_serves(self):
        """A take-over KILLed when its warm-up child is the service of the new runtime already."""
        self.machine = self.s
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('*db=up*web=up*) wok=yes; break ;;'), 1)
        script.write_text(whole.replace('*db=up*web=up*) wok=yes; break ;;', '*db=up*web=up*) : ;;'))
        take = popen(self.s, 'take-over')
        self.assertTrue(until(lambda: run_pids(self.rig, self.runtime), 90), 'the warm-up never started')
        pid = run_pids(self.rig, self.runtime)[0]
        self.addCleanup(self.end, pid)
        os.kill(take.pid, signal.SIGKILL)
        take.communicate(timeout=60)
        script.write_text(whole)
        self.assertTrue(alive(pid) and serving(self.runtime), 'the warm-up child does not serve')
        return pid

    def ended_by(self, pid, *command):
        """``command`` ends the child: it never says so while the child lives, and nothing serves afterwards."""
        rc, out, err = self.finish_waiting(popen(self.s, *command))
        lived = alive(pid)
        self.assertFalse(lived and re.search(r'stopped \(confirmed\)|STOPPED\n|not running|RECOVERED', out + err),
                         '%s said stopped while the child lived: %s' % (command[0], out + err))
        self.assert_gone(pid, 'a take-over killed in its warm-up, then %s' % command[0])
        self.assertEqual(rc, 0, out + err)
        self.assertIn('service=stopped', text(self.s.run('role')))
        return out + err

    def recovered(self, pid):
        self.assertIn('stopped (confirmed)', self.ended_by(pid, 'recover'))
        self.assert_left_as_spare()
        self.assertFalse((self.s.base / 'runtime.next.json').exists())

    def test_recover_ends_a_child_that_is_not_the_service_yet(self):
        self.recovered(self.killed())

    def test_recover_ends_a_child_that_serves(self):
        self.recovered(self.killed_while_it_serves())

    def test_fence_ends_a_child_that_is_not_the_service_yet(self):
        self.assertIn(ACK % 5, self.ended_by(self.killed(), 'fence', '5'))

    def test_fence_ends_a_child_that_serves(self):
        self.assertIn(ACK % 5, self.ended_by(self.killed_while_it_serves(), 'fence', '5'))

    def test_stop_ends_a_child_that_is_not_the_service_yet(self):
        self.assertIn('STOPPED', self.ended_by(self.killed(), 'stop'))
        self.assertEqual(self.s.run('recover').returncode, 0)
        self.assert_left_as_spare()

    def test_role_and_start_never_take_the_child_for_stopped(self):
        pid = self.killed()
        role = text(self.s.run('role'))
        status = text(self.s.run('status'))
        start = self.s.run('start')
        take = self.s.run('take-over')
        self.assertTrue(alive(pid) and not run_pids(self.rig, self.runtime), 'the child was not held')
        self.assertNotIn('service=stopped', role)
        self.assertIn('service=running', role)
        self.assertNotIn('service is NOT running', status)
        for refused in (start, take):
            self.assertNotEqual(refused.returncode, 0, text(refused))
            self.assertNotRegex(text(refused), r'is stopped|stopped \(confirmed\)|STARTED')

    def test_a_kill_right_after_the_fork_leaves_a_child_that_recover_can_name(self):
        whole = (self.s.here / 'orc.sh').read_text()
        self.signal_at_the_fork(self.s, 'KILL')
        self.slow_warm_up(self.s)
        take = popen(self.s, 'take-over')
        pid = self.warm_child()
        take.communicate(timeout=60)
        self.assertEqual(take.returncode, -signal.SIGKILL)
        (self.s.here / 'orc.sh').write_text(whole)
        self.recovered(pid)

    def another_process(self, changed):
        """Something holds the child's lock, and the pid file names a process that differs from the child in one word
        (the value after ``changed``, or the script): it is never signalled, and never taken for stopped."""
        pid = self.killed()
        lock, record = self.s.base / 'warm-up.lock', self.s.base / 'logs' / 'take-over-warm-up' / 'warm-up.pid'
        self.assertTrue(lock.is_file() and record.is_file(), 'the warm-up child is not recorded')
        self.assertEqual(record.read_text().strip(), str(pid))
        self.ended_by(pid, 'stop')
        self.bound(self.s, 1)
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('[ $si -lt 30 ]'), 1)
        script.write_text(whole.replace('[ $si -lt 30 ]', '[ $si -lt 1 ]'))
        program = self.s.base / 'install' / 'current' / 'kit' / 'office_service.py'
        words = ['run', '--root', str(self.runtime), '--logs', str(record.parent), '--config',
                 str(self.s.base / 'runtime.next.json'), '--port', '7443', '--stop-seconds', '5']
        if changed == 'the script':
            program = self.rig.top / 'office_service.py'
        else:
            words[words.index(changed) + 1] += 'x'
        program.write_text('import fcntl, time\nfd = open(%r, "a")\nfcntl.flock(fd, fcntl.LOCK_EX)\n'
                           'print("held", flush=True)\ntime.sleep(120)\n' % str(lock))
        decoy = subprocess.Popen([sys.executable, str(program)] + words, stdout=subprocess.PIPE)
        self.addCleanup(lambda: (decoy.kill(), decoy.communicate()))
        self.assertEqual(decoy.stdout.readline().strip(), b'held')
        record.write_text('%d\n' % decoy.pid)
        result = self.s.run('stop')
        self.assertIsNone(decoy.poll(), 'a process with another %s was signalled' % changed)
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertNotIn('STOPPED\n', text(result))

    def test_a_process_with_another_settings_file_is_never_signalled(self):
        self.another_process('--config')

    def test_a_process_with_another_runtime_is_never_signalled(self):
        self.another_process('--root')

    def test_a_process_of_another_script_is_never_signalled(self):
        self.another_process('the script')

    def test_a_child_that_does_not_end_on_term_is_killed(self):
        pid = self.killed_while_it_serves()
        os.kill(pid, signal.SIGSTOP)             # a TERM stays pending
        self.bound(self.s, 2)
        self.ended_by(pid, 'stop')


class KilledWarmUpUnmanagedF3bu(KilledWarmUpF3bu):
    """The same on a spare without systemd: the stop goes another way (service.pid, child.lock)."""

    def setUp(self):
        super().setUp()
        (self.s.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service').unlink()
        write_exec(self.rig.bin / 'loginctl', '#!/bin/sh\necho Linger=no\n')

    def test_a_take_over_after_the_recover_starts_its_own_service(self):
        # The records of the killed warm-up do not stand in the way of the next take-over.
        self.recovered(self.killed())
        result = self.s.run('take-over')
        role = text(self.s.run('role'))
        self.s.run('stop')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn('service=running', role)


class WarmUpLockFileF3bu(TakeOverBase):
    def test_a_link_at_the_warm_up_lock_is_refused_and_nothing_is_changed(self):
        target = self.rig.top / 'elsewhere'
        os.symlink(str(target), str(self.s.base / 'warm-up.lock'))
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('warm-up.lock is a symbolic link: refused', text(result))
        self.assertFalse(target.exists(), 'the link was followed')
        self.assertNotIn('service=stopped', text(self.s.run('role')))
        (self.s.base / 'warm-up.lock').unlink()
        self.assert_left_as_spare()

    def test_a_link_at_the_pid_file_is_replaced_and_not_followed(self):
        target = self.rig.top / 'elsewhere'
        folder = self.s.base / 'logs' / 'take-over-warm-up'
        folder.mkdir()
        os.symlink(str(target), str(folder / 'warm-up.pid'))
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse(target.exists(), 'the link was followed')
        self.assertTrue((folder / 'warm-up.pid').is_file() and not (folder / 'warm-up.pid').is_symlink())


class InterruptedWarmUpF3bu(SlowWarmUp, TakeOverBase):
    """INT, TERM and HUP in the warm-up of a take-over leave nothing, also between the fork and WPID=$!."""

    def rolled_back(self, take, pid):
        rc, out, err = finish(take)
        self.assertFalse(alive(pid), 'the interrupted take-over ended (rc=%s) and left its warm-up child: %s' % (rc, err))
        self.assert_gone(pid, 'an interrupted warm-up')
        self.assertEqual(rc, 1, out + err)
        self.assertIn('its service is stopped (confirmed)', err)
        self.assert_left_as_spare()
        self.assertFalse((self.s.base / 'runtime.next.json').exists())
        self.assertIn('service=stopped', text(self.s.run('role')))

    def interrupted(self, sig, group):
        self.slow_warm_up(self.s)
        take = popen(self.s, 'take-over')
        pid = self.warm_child()
        (os.killpg if group else os.kill)(take.pid, sig)
        self.rolled_back(take, pid)

    def test_term(self):
        self.interrupted(signal.SIGTERM, False)

    def test_int_to_the_group(self):
        self.interrupted(signal.SIGINT, True)

    def test_hup_to_the_group(self):
        self.interrupted(signal.SIGHUP, True)

    def at_the_fork(self, name):
        self.slow_warm_up(self.s)
        self.signal_at_the_fork(self.s, name)
        rc, out, err = finish(popen(self.s, 'take-over'))
        left = self.children('runtime.next.json')
        for pid in left:
            self.addCleanup(self.end, pid)
        self.assertEqual(left, [], '%s between the fork and WPID=$!: the child was left' % name)
        self.assertEqual(rc, 1, out + err)
        self.assertIn('TAKE-OVER FAILED: interrupted', err)
        self.assert_left_as_spare()
        self.assertIn('service=stopped', text(self.s.run('role')))

    def test_term_between_the_fork_and_the_pid(self):
        self.at_the_fork('TERM')

    def test_int_between_the_fork_and_the_pid(self):
        self.at_the_fork('INT')

    def test_hup_between_the_fork_and_the_pid(self):
        self.at_the_fork('HUP')


class DrillChildrenF3bu(SlowWarmUp, TwoMachines):
    """Property 3: a drill's children run on the scratch runtime. They are not this machine's service."""

    def setUp(self):
        super().setUp()
        self.p.service_running()
        self.assertEqual(self.p.run('ship').returncode, 0)
        (self.p.home / '.fake-systemd-active').unlink()
        self.rig.same_name(True)

    def scratch_left(self):
        folder = self.s.base / 'drill-scratch'
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def not_the_service(self, pid):
        """role says stopped, a fence is confirmed and a start works, and the drill's child is left alone."""
        self.assertIn('service=stopped', text(self.s.run('role')))
        self.p.role('fenced 2')                    # as after a take-over: a start is this machine's business now
        self.s.role('primary 2')
        start = self.s.run('start')
        self.assertEqual(start.returncode, 0, text(start))
        self.assertIn('service=running', text(self.s.run('role')))
        fence = self.s.run('fence', '5')
        self.assertEqual((fence.returncode, fence.stdout.decode().strip()), (0, ACK % 5), text(fence))
        self.assertFalse(serving(self.s.base / 'runtime'))
        self.assertTrue(alive(pid), 'the child of the drill was signalled')

    def test_the_child_of_a_drill_killed_in_its_warm_up(self):
        self.slow_warm_up(self.s, 'drill.json')
        drill = popen(self.s, 'drill')
        pid = self.warm_child()
        os.kill(drill.pid, signal.SIGKILL)
        drill.communicate(timeout=60)
        self.not_the_service(pid)
        self.assertEqual(run_pids(self.rig, self.s.base / 'drill-scratch' / self.scratch_left()[0] / 'runtime'), [],
                         'the child was not held')

    def test_the_scratch_service_of_a_killed_drill(self):
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('*db=up*web=up*) up=yes; break ;;'), 1)
        script.write_text(whole.replace('*db=up*web=up*) up=yes; break ;;', '*db=up*web=up*) : ;;'))
        drill = popen(self.s, 'drill')
        def second():
            left = self.scratch_left()
            return run_pids(self.rig, self.s.base / 'drill-scratch' / left[0] / 'runtime')[1:] if left else []
        self.assertTrue(until(second, 90), 'the scratch service never started')
        pid = second()[0]
        self.addCleanup(self.end, pid)
        os.kill(drill.pid, signal.SIGKILL)
        drill.communicate(timeout=60)
        script.write_text(whole)
        self.not_the_service(pid)

    def ended(self, drill, sig):
        rc, out, err = finish(drill)
        left = self.children('drill.json')
        for pid in left:
            self.addCleanup(self.end, pid)
        self.assertEqual(left, [], '%s: the drill ended and left its warm-up child' % sig)
        self.assertEqual(rc, 1, out + err)
        self.assertIn('interrupted', read(self.s.base / 'drill.last'))
        self.assertEqual(self.scratch_left(), [])

    def interrupted(self, sig, group):
        self.slow_warm_up(self.s, 'drill.json')
        drill = popen(self.s, 'drill')
        self.warm_child()
        (os.killpg if group else os.kill)(drill.pid, sig)
        self.ended(drill, sig.name)

    def test_a_drill_that_gets_term_in_its_warm_up_leaves_nothing(self):
        self.interrupted(signal.SIGTERM, False)

    def test_a_drill_that_gets_int_with_its_group_in_its_warm_up_leaves_nothing(self):
        self.interrupted(signal.SIGINT, True)

    def test_a_drill_that_gets_hup_with_its_group_in_its_warm_up_leaves_nothing(self):
        self.interrupted(signal.SIGHUP, True)

    def test_a_drill_that_gets_term_between_the_fork_and_the_pid_leaves_nothing(self):
        self.slow_warm_up(self.s, 'drill.json')
        self.signal_at_the_fork(self.s, 'TERM')
        self.ended(popen(self.s, 'drill'), 'TERM between the fork and WPID=$!')


class SecondSignal(SlowWarmUp):
    """kittrial-f3bu2: a second INT, TERM or HUP while the way back of a take-over or the end of a drill runs."""

    def second(self, name, anchor, before=''):
        """orc.sh sends itself ``name`` at ``anchor``, a place that only runs once: after it, or before the part of it
        that follows ``before``."""
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count(anchor), 1)
        head = before or anchor
        self.assertTrue(anchor.startswith(head))
        script.write_text(whole.replace(anchor, '%s  kill -%s $$\n%s' % (head, name, anchor[len(head):])))

    def ctrl_c_twice(self, process, pid):
        """Two INT to the whole group, as from a terminal, the second while child_stop waits for the child: the child is
        stopped (its TERM stays pending) until the second INT is sent. kill returns before the child has stopped, and a
        TERM that comes in between ends it: so the first INT is sent only when its state is T."""
        os.kill(pid, signal.SIGSTOP)
        self.assertTrue(until(lambda: stopped(pid), 20), 'the child was not stopped')
        os.killpg(process.pid, signal.SIGINT)
        waits = until(lambda: waits_in_child_stop(process.pid), 20)
        os.killpg(process.pid, signal.SIGINT)
        os.kill(pid, signal.SIGCONT)
        self.assertTrue(waits, 'the way back never waited for the child')


class SecondSignalTakeOverF3bu2(SecondSignal, TakeOverBase):
    """The way back of a take-over ends whole."""

    def begin(self):
        take = popen(self.s, 'take-over')
        return take, self.warm_child()

    def whole(self, take, pid):
        rc, out, err = finish(take)
        self.assertEqual(rc, 1, 'the way back was cut off: rc=%s %s' % (rc, out + err))
        self.assertIn('TAKE-OVER FAILED: interrupted. This machine is spare again', err)
        self.assertIn('its service is stopped (confirmed) and its own runtime is back in place', err)
        self.assert_gone(pid, 'a second signal in the way back')
        self.assert_left_as_spare()
        self.assertFalse((self.s.base / 'runtime.next.json').exists())
        self.assertEqual([p.name for p in self.s.base.glob('runtime.spare-*')], [])
        self.assertIn('service=stopped', text(self.s.run('role')))

    def cut(self, name, anchor, before=''):
        self.slow_warm_up(self.s)
        self.second(name, anchor, before)
        take, pid = self.begin()
        os.kill(take.pid, signal.SIGTERM)
        self.whole(take, pid)

    def in_warm_end(self, name):
        self.cut(name, '\nwarm_end() {\n  wer=0\n')

    def in_put_back(self, name):
        # The worst moment: the restored runtime is moved away and the spare's own is not back yet.
        self.cut(name, '      fi\n      mvnr "$ASIDE" "$RT" || return 1\n', '      fi\n')

    def test_term_in_warm_end(self):
        self.in_warm_end('TERM')

    def test_int_in_warm_end(self):
        self.in_warm_end('INT')

    def test_hup_in_warm_end(self):
        self.in_warm_end('HUP')

    def test_term_in_put_back(self):
        self.in_put_back('TERM')

    def test_int_in_put_back(self):
        self.in_put_back('INT')

    def test_hup_in_put_back(self):
        self.in_put_back('HUP')

    def test_hup_first_to_the_group_then_term_in_warm_end(self):
        # kittrial-q2yk: HUP as the first signal, to the whole group as a hang-up sends it.
        self.slow_warm_up(self.s)
        self.second('TERM', '\nwarm_end() {\n  wer=0\n')
        take, pid = self.begin()
        os.killpg(take.pid, signal.SIGHUP)
        self.whole(take, pid)

    def test_a_second_ctrl_c_while_the_child_is_awaited(self):
        self.slow_warm_up(self.s)
        take, pid = self.begin()
        self.ctrl_c_twice(take, pid)
        self.whole(take, pid)


class SecondSignalDrillF3bu2(SecondSignal, TwoMachines):
    """The end of a drill ends whole: drill.last is written and no scratch folder is left."""

    def setUp(self):
        super().setUp()
        self.p.service_running()
        self.assertEqual(self.p.run('ship').returncode, 0)
        self.rig.same_name(True)
        self.slow_warm_up(self.s, 'drill.json')

    def begin(self):
        drill = popen(self.s, 'drill')
        return drill, self.warm_child()

    def whole(self, drill, pid):
        rc, out, err = finish(drill)
        self.assertEqual(rc, 1, 'the end of the drill was cut off: rc=%s %s' % (rc, out + err))
        self.assertFalse(alive(pid), 'the warm-up child of the drill was left')
        last = read(self.s.base / 'drill.last')
        self.assertRegex(last, r'^drill .*: copy [0-9TZ]+, FAILED: interrupted\n$')
        self.assertIn(last, out)
        folder = self.s.base / 'drill-scratch'
        self.assertEqual([p.name for p in folder.iterdir()] if folder.is_dir() else [], [])

    def cut(self, name):
        self.second(name, '\nwarm_end() {\n  wer=0\n')
        drill, pid = self.begin()
        os.kill(drill.pid, signal.SIGTERM)
        self.whole(drill, pid)

    def test_term_in_drill_end(self):
        self.cut('TERM')

    def test_int_in_drill_end(self):
        self.cut('INT')

    def test_hup_in_drill_end(self):
        self.cut('HUP')

    def test_hup_first_to_the_group_then_term_in_drill_end(self):
        # kittrial-q2yk: HUP as the first signal, to the whole group as a hang-up sends it.
        self.second('TERM', '\nwarm_end() {\n  wer=0\n')
        drill, pid = self.begin()
        os.killpg(drill.pid, signal.SIGHUP)
        self.whole(drill, pid)

    def test_a_second_ctrl_c_while_the_child_is_awaited(self):
        drill, pid = self.begin()
        self.ctrl_c_twice(drill, pid)
        self.whole(drill, pid)


class DrillBoundQ2yk(TwoMachines):
    """kittrial-q2yk: the end of a drill has a time limit: TERM, 30 seconds, KILL. A scratch service that ignores TERM
    or is stopped does not hold orc.lock; after its KILL its database and web children are gone too (PDEATHSIG), the
    scratch folder is deleted and the lock is free. No hook shortens the 30 seconds: these tests wait them. Each has its
    own limit, under the 120 s a fake service lives, so on a head without the bound it fails by assertion."""

    LIMIT = 90

    def setUp(self):
        super().setUp()
        self.p.service_running()
        self.assertEqual(self.p.run('ship').returncode, 0)
        self.rig.same_name(True)
        self.drill = None

    def tearDown(self):
        if self.drill is not None and self.drill.poll() is None:
            os.killpg(self.drill.pid, signal.SIGKILL)
            self.drill.communicate()
        for pid in self.ours():
            os.kill(pid, signal.SIGKILL)
        super().tearDown()

    def service_pids(self):
        return [int(line.partition(' ')[0]) for line in read(self.rig.fake / 'run-pids').splitlines()
                if '/drill-scratch/' in line.partition(' ')[2]]

    def child_pids(self):
        return [int(word) for word in read(self.rig.fake / 'run-children').split()]

    def ours(self):
        """The drill's services and their children that still live (each checked by its argv: this rig's)."""
        mine = set(self.service_pids()) | set(self.child_pids())
        return [pid for pid, _, _, argv in processes()
                if pid in mine and alive(pid) and any(str(self.rig.top) in word for word in argv)]

    def start(self, mode, hold=False):
        """The drill, with a scratch service in ``mode`` (FAKE_SERVICE run-hard). ``hold``: the drill keeps asking
        for health and does not go on to the check, so a test can signal it while the scratch service runs."""
        (self.rig.fake / 'run-hard').write_text(mode)
        if hold:
            script = self.s.here / 'orc.sh'
            whole = script.read_text()
            self.assertEqual(whole.count('*db=up*web=up*) up=yes; break ;;'), 1)
            script.write_text(whole.replace('*db=up*web=up*) up=yes; break ;;', '*db=up*web=up*) : ;;'))
        self.began = time.monotonic()
        self.drill = popen(self.s, 'drill')

    def scratch_service(self):
        """The pid of the scratch service, once it has started its two children."""
        self.assertTrue(until(lambda: len(self.child_pids()) == 2 and len(self.service_pids()) >= 2, 60),
                        'the scratch service never started its children')
        return self.service_pids()[-1]

    def ended(self):
        try:
            out, err = self.drill.communicate(timeout=self.LIMIT)
        except subprocess.TimeoutExpired:
            os.killpg(self.drill.pid, signal.SIGKILL)
            out, err = self.drill.communicate()
            self.fail('the drill did not end within %d seconds: %s' % (self.LIMIT, (out + err).decode()))
        return self.drill.returncode, out.decode(), err.decode(), time.monotonic() - self.began

    def assert_nothing_left(self, why):
        self.assertEqual(len(self.child_pids()), 2, 'the scratch service started no children')
        self.assertTrue(until(lambda: not self.ours(), 10), '%s: left running: %s' % (why, self.ours()))
        folder = self.s.base / 'drill-scratch'
        self.assertEqual([p.name for p in folder.iterdir()] if folder.is_dir() else [], [], why)
        lock = self.s.base / 'orc.lock'
        self.assertTrue(lock.is_file())
        free = subprocess.run(['flock', '-n', '-E', '75', str(lock), 'true'])
        self.assertEqual(free.returncode, 0, '%s: orc.lock is still held' % why)

    def killed(self, out, pid):
        self.assertIn('orc: WARNING: the scratch service (pid %d) did not stop within 30 seconds of TERM: it was '
                      'killed\n' % pid, out)

    def child_stop_waits(self):
        return waits_in_child_stop(self.drill.pid)

    def passed_although_killed(self, mode):
        self.start(mode)
        pid = self.scratch_service()
        rc, out, err, seconds = self.ended()
        self.assertEqual(rc, 0, out + err)
        last = read(self.s.base / 'drill.last')
        self.assertRegex(last, r'^drill .*: copy [0-9TZ]+, 2 projects restored, check PASSED\n$')
        self.assertIn(last, out)
        self.killed(out, pid)
        self.assertGreaterEqual(seconds, 30, 'killed before the 30 seconds')
        self.assert_nothing_left('a scratch service that %s' % mode)

    def test_a_scratch_service_that_ignores_term_is_killed_after_30_seconds(self):
        self.passed_although_killed('ignore')

    def test_a_stopped_scratch_service_is_killed_after_30_seconds(self):
        self.passed_although_killed('stop')

    def interrupted(self, out, pid):
        last = read(self.s.base / 'drill.last')
        self.assertRegex(last, r'^drill .*: copy [0-9TZ]+, FAILED: interrupted\n$')
        self.assertIn(last, out)
        self.killed(out, pid)

    def test_a_second_term_while_the_drill_waits_for_the_scratch_service(self):
        self.start('ignore', hold=True)
        pid = self.scratch_service()
        os.kill(self.drill.pid, signal.SIGTERM)
        self.assertTrue(until(self.child_stop_waits, 30), 'the end of the drill never waited for the scratch service '
                                                          'with a limit')
        os.kill(self.drill.pid, signal.SIGTERM)
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 1, out + err)
        self.interrupted(out, pid)
        self.assert_nothing_left('a second TERM')

    def test_hup_first_to_the_group_while_the_scratch_service_ignores_term(self):
        # As a hang-up does: to the whole group. The scratch service runs under nohup: HUP does not reach it.
        self.start('ignore', hold=True)
        pid = self.scratch_service()
        os.killpg(self.drill.pid, signal.SIGHUP)
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 1, out + err)
        self.interrupted(out, pid)
        self.assert_nothing_left('HUP first')

    def test_a_scratch_service_that_stops_at_term_ends_the_drill_as_before(self):
        self.start('children')
        self.scratch_service()
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 0, out + err)
        last = read(self.s.base / 'drill.last')
        self.assertRegex(last, r'^drill .*: copy [0-9TZ]+, 2 projects restored, check PASSED\n$')
        self.assertIn(last, out)
        self.assertNotIn('WARNING', out + err)
        self.assert_nothing_left('a scratch service that stops at TERM')

    # kittrial-q2yk round 2. P1: the WARNING only when child_stop itself sent the KILL. P2: a signal between the start of
    # the scratch service and DPID=$! leaves no service, also when that service has the number that $! held before (round
    # 3). P3: a signal before that start signals no older pid ($! is the warm-up child's then, which ended long ago).
    # P4: the limit is 30 seconds, from the TERM.
    RESTORED = '\n  [ -z "$bad" ] || { drill_end '
    START = '\n  nohup "$PY" "$KIT/office_service.py" run --root "$RUN" --logs "$SCR/logs"'
    KNOWN = '\n  DPID=$!\n'
    VERIFY = '\n  if "$PY" "$KIT/tools/office_verify.py"'

    def put(self, anchor, words):
        """``words`` run in the drill at one exact line: just before the line that ``anchor`` begins, on that line."""
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count(anchor), 1)
        script.write_text(whole.replace(anchor, '\n  %s; %s' % (words, anchor[1:].lstrip(' '))))

    def log_kills(self):
        """Every kill of orc.sh is written to the file kills with its arguments, then done. kill is built into the shell,
        so a function of that name in front of it is what sees them all, also one to a pid that no process has."""
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('\numask 077\n'), 1)
        self.kills = self.rig.fake / 'kills'
        script.write_text(whole.replace('\numask 077\n', "\numask 077\nkill() { echo \"$*\" >> '%s'; command kill \"$@\"; }\n"
                                        % self.kills))

    def kills_after_the_mark(self):
        """The pid that $! held at the mark, and the kills after it (without  kill -0  and the test's own signal)."""
        before, mark, after = read(self.kills).partition('mark ')
        self.assertTrue(mark, 'the drill never came to the line')
        lines = after.splitlines()
        own = ['-%s %d' % (name, self.drill.pid) for name in ('TERM', 'INT', 'HUP')]
        self.assertIn(lines[1], own)
        return lines[0], [line for line in lines[2:] if not line.startswith('-0 ')], before

    # P1 ------------------------------------------------------------------------------------------------------------
    def killed_from_outside(self, out, err, rc):
        self.assertNotIn('did not stop within', out + err)
        self.assertNotIn('WARNING', out + err)
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(read(self.s.base / 'drill.last'), r'^drill .*: copy [0-9TZ]+, 2 projects restored, check PASSED\n$')
        self.assert_nothing_left('a scratch service killed from outside')

    def test_a_service_killed_from_outside_before_the_end_is_not_said_to_ignore_term(self):
        self.put(self.VERIFY, '/bin/kill -KILL "$DPID"')
        self.start('children')
        rc, out, err, _ = self.ended()
        self.killed_from_outside(out, err, rc)

    def test_a_service_killed_from_outside_within_the_30_seconds_is_not_said_to_ignore_term(self):
        self.start('note')
        pid = self.scratch_service()
        self.assertTrue(until(lambda: read(self.rig.fake / 'run-term'), 60), 'the TERM never came')
        os.kill(pid, signal.SIGKILL)
        rc, out, err, _ = self.ended()
        self.killed_from_outside(out, err, rc)

    # P2 ------------------------------------------------------------------------------------------------------------
    def between(self, name):
        """The signal comes on the line of DPID=$!, before it, when the service has its two children."""
        self.put(self.KNOWN, 'while [ ! -e "$SCR/logs/hard-ready" ]; do sleep 0.1; done; kill -%s $$' % name)
        self.start('children')
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 1, out + err)
        self.assertRegex(read(self.s.base / 'drill.last'), r'^drill .*: copy [0-9TZ]+, FAILED: interrupted\n$')
        self.assert_nothing_left('%s between the start of the scratch service and DPID=$!' % name)

    def test_term_between_the_start_and_the_pid(self):
        self.between('TERM')

    def test_int_between_the_start_and_the_pid(self):
        self.between('INT')

    def test_hup_between_the_start_and_the_pid(self):
        self.between('HUP')

    def test_term_at_once_after_the_start_goes_to_the_new_service(self):
        self.log_kills()
        self.put(self.KNOWN, 'echo "mark $!" >> "%s"; kill -TERM $$' % self.kills)
        self.start('children')
        rc, out, err, _ = self.ended()
        new, kills, _ = self.kills_after_the_mark()
        self.assertEqual(kills[:1], ['-TERM %s' % new], 'the new service got no TERM')
        self.assertEqual({line.split()[1] for line in kills}, {new})
        self.assertEqual(rc, 1, out + err)
        self.assertFalse(alive(int(new)), 'the scratch service was left')
        self.assertEqual(self.ours(), [])
        self.assertEqual(list((self.s.base / 'drill-scratch').glob('*')), [])

    # The number of the new service is the one that $! held before the fork (a number that was given back is given again).
    def test_term_between_the_start_and_a_pid_that_is_the_older_one(self):
        # A changed copy starts the service some lines earlier, so for the script $! is the same number, that of the
        # living service, before the place of its fork and after it. (The next test has the kernel do it.)
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual((whole.count(self.START), whole.count(self.RESTORED)), (1, 1))
        begin = whole.index(self.START)
        end = whole.index('\n', begin + 1)
        launch = whole[begin:end]
        self.assertTrue(launch.endswith(' 9>&- &'))
        whole = whole[:begin] + whole[end:]
        after = whole.index('\n', whole.index(self.RESTORED) + 1)
        script.write_text(whole[:after] + launch + whole[after:])
        self.between('TERM')

    def test_term_between_the_start_and_a_pid_that_the_kernel_gave_again(self):
        # In a pid namespace of its own, where the last number given can be set. The namespace takes every process with
        # it at its end, so what the drill leaves is looked at inside.
        # (unshare --fork leaves TERM and INT ignored in what it runs, and a shell cannot trap those: undone first.)
        usual = ('import os, signal, sys\nfor n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n'
                 '    signal.signal(n, signal.SIG_DFL)\nos.execv(sys.argv[1], sys.argv[1:])\n')
        space = ['unshare', '--user', '--map-current-user', '--keep-caps', '--pid', '--fork', '--mount-proc',
                 sys.executable, '-c', usual, shutil.which(SH), '-c']
        try:
            can = subprocess.run(space + ['echo 5000 > /proc/sys/kernel/ns_last_pid && { : & [ $! = 5001 ]; }'],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0
        except OSError:
            can = False
        if not can:
            self.skipTest('no pid namespace of its own can be made here')
        numbers = self.rig.fake / 'numbers'
        self.put(self.START, 'echo "$!" > "%s"; echo $(($! - 1)) > /proc/sys/kernel/ns_last_pid' % numbers)
        self.put(self.KNOWN, 'echo "$!" >> "%s"; while [ "$(grep -c /drill-scratch/ "$FAKE_DIR/run-pids")" != 2 ]; do '
                             'sleep 0.1; done; kill -TERM $$' % numbers)
        done = subprocess.run(space + ['"$@"; echo "rc=$?"; read -r new < "$FAKE_DIR/numbers"; '
                                       'if kill -0 "$new" 2>/dev/null; then echo LEFT; else echo gone; fi',
                                       'sh', SH, str(self.s.here / 'orc.sh'), 'drill'],
                              cwd=str(self.s.here), env=machine_env(self.s), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, timeout=self.LIMIT)
        before, after = read(numbers).split()
        self.assertEqual(before, after, 'the kernel gave another number: nothing is tested')
        self.assertEqual(len(self.service_pids()), 2)
        self.assertEqual(set(self.service_pids()), {int(before)})
        self.assertEqual(done.stdout.decode().splitlines()[-2:], ['rc=1', 'gone'], text(done))
        self.assertRegex(read(self.s.base / 'drill.last'), r'^drill .*: copy [0-9TZ]+, FAILED: interrupted\n$')
        self.assertEqual(list((self.s.base / 'drill-scratch').glob('*')), [])

    def test_the_scratch_service_ignores_no_term(self):
        # A signal that the drill only notes must not be one that its child ignores: TERM is how the service is ended.
        self.start('children', hold=True)
        pid = self.scratch_service()
        ignored = int(re.search(r'^SigIgn:\s*([0-9a-f]+)$', read('/proc/%d/status' % pid), re.M).group(1), 16)
        self.assertEqual(ignored >> (signal.SIGTERM - 1) & 1, 0, 'the scratch service ignores TERM')
        os.kill(self.drill.pid, signal.SIGTERM)
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 1, out + err)
        self.assertNotIn('WARNING', out + err)
        self.assert_nothing_left('TERM while the scratch service runs')

    # P3 ------------------------------------------------------------------------------------------------------------
    def before(self, name, anchor=START):
        """The signal comes before the fork, just before it or some lines earlier: $! still names the warm-up child. Only
        a scratch service that was started all the same gets a signal, never the older pid."""
        self.log_kills()
        self.put(anchor, 'echo "mark $!" >> "%s"; kill -%s $$' % (self.kills, name))
        self.start('children')
        rc, out, err, _ = self.ended()
        old, kills, earlier = self.kills_after_the_mark()
        self.assertEqual(old, str(self.service_pids()[0]), '$! is not the warm-up child: nothing is tested')
        self.assertIn('-TERM %s\n' % old, earlier)        # its own end, when it lived: the log sees such a kill
        self.assertFalse(alive(int(old)))
        signalled = {line.split()[1] for line in kills}
        self.assertNotIn(old, signalled, 'a signal to an old pid')
        self.assertLessEqual(len(signalled), 1)
        if anchor != self.START:
            self.assertEqual((kills, len(self.service_pids())), ([], 1), 'the drill went on after the signal')
        self.assertEqual(rc, 1, out + err)
        self.assertRegex(read(self.s.base / 'drill.last'), r'^drill .*: copy [0-9TZ]+, FAILED: interrupted\n$')
        self.assertEqual(self.ours(), [])
        self.assertEqual(list((self.s.base / 'drill-scratch').glob('*')), [])

    def test_term_before_the_start_signals_no_older_pid(self):
        self.before('TERM')

    def test_term_some_lines_before_the_start_signals_no_older_pid(self):
        self.before('TERM', self.RESTORED)

    def test_int_before_the_start_signals_no_older_pid(self):
        self.before('INT')

    def test_hup_before_the_start_signals_no_older_pid(self):
        self.before('HUP')

    # P4 ------------------------------------------------------------------------------------------------------------
    def test_the_limit_is_30_seconds_from_the_term(self):
        # child_stop waits in steps of  sleep 0.1 . Both are measured from the TERM: the time, and the steps (on a busy
        # machine 25 seconds of steps can take 30 seconds).
        steps = self.rig.fake / 'steps'
        write_exec(self.rig.bin / 'sleep', '#!/bin/sh\n[ "$1" != 0.1 ] || echo "$PPID" >> \'%s\'\n'
                                           'exec /bin/sleep "$@"\n' % steps)
        self.put(self.START, ': > "%s"' % steps)          # (not the steps of the end of the warm-up)
        self.start('note')
        pid = self.scratch_service()
        self.assertTrue(until(lambda: read(self.rig.fake / 'run-term'), 60), 'the TERM never came')
        self.assertTrue(until(lambda: not alive(pid), self.LIMIT), 'never killed')
        gone = time.clock_gettime(time.CLOCK_BOOTTIME)
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 0, out + err)
        came = [float(word) for word in read(self.rig.fake / 'run-term').split()]
        self.assertEqual(len(came), 1, 'TERM came more than once')
        self.assertGreaterEqual(gone - came[0], 30, 'killed before the 30 seconds')
        waited = [line for line in read(steps).splitlines() if line == str(self.drill.pid)]
        self.assertEqual(len(waited), 300, 'not 30 seconds of steps of 0.1')
        self.killed(out, pid)
        self.assert_nothing_left('the limit')

    def test_a_drill_whose_check_failed_and_whose_service_ignores_term(self):
        (self.rig.fake / 'verify-fail').write_text('')
        self.start('ignore')
        pid = self.scratch_service()
        rc, out, err, _ = self.ended()
        self.assertEqual(rc, 1, out + err)
        last = read(self.s.base / 'drill.last')
        self.assertRegex(last, r'^drill .*: copy [0-9TZ]+, 2 projects restored, check FAILED \(see [^\n]*drill\.out\)\n$')
        self.assertIn(last, out)
        self.killed(out, pid)
        self.assert_nothing_left('a failed check and a service that ignores TERM')


class ShipRecordRequiredR4(TwoMachines):
    """A-R3-03 M5: a copy without orc-ship.json (an r2 copy) is refused by receive, take-over and the drill."""

    def setUp(self):
        super().setUp()
        self.rig.open_handover()
        self.rig.same_name(True)
        self.p.service_running()
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        self.stamp = (self.s.base / 'copies' / 'last').read_text().strip()

    def strip_record(self, copy):
        os.chmod(str(copy), 0o700)
        (copy / 'orc-ship.json').unlink()
        subprocess.run('find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
                       shell=True, cwd=str(copy), check=True)

    def test_receive_refuses_a_copy_without_the_ship_record(self):
        src = self.rig.top / 'r2' / self.stamp
        shutil.copytree(str(self.s.base / 'copies' / self.stamp), str(src))
        shutil.rmtree(str(self.s.base / 'copies' / self.stamp))
        self.strip_record(src)
        stream = self.rig.top / 'r2.tar'
        with tarfile.open(str(stream), 'w') as tar:
            tar.add(str(src), arcname=self.stamp)
        result = self.s.run('receive', self.stamp, stdin=stream.read_bytes())
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('orc-ship.json is missing', text(result))
        self.assertFalse((self.s.base / 'copies' / self.stamp).exists())

    def test_take_over_refuses_a_copy_without_the_ship_record(self):
        self.strip_record(self.s.base / 'copies' / self.stamp)
        (self.p.home / '.fake-systemd-active').unlink()
        self.service_on(self.s)
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('copy %s does not check out; passing over it' % self.stamp, text(result))
        self.assertIn('no copy here checks out', text(result))
        self.assertEqual(self.s.role_now(), ['spare', '1'])
        self.assertFalse(self.s.is_running())

    def test_the_drill_refuses_a_copy_without_the_ship_record(self):
        self.strip_record(self.s.base / 'copies' / self.stamp)
        result = self.s.run('drill')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('copy %s does not check out; passing over it' % self.stamp, text(result))
        self.assertIn('no copy checks out', text(result))
        self.assertEqual([c for c in self.rig.calls() if ' restore-new ' in c and '--help' not in c], [])


class WebAfterCopyR4(ShipRig):
    """A-R3-03 M3a: a backup that replaces the source after the copy read it (the copy matches what ship measured
    before) stops the ship by the after-copy compare, and is named."""

    def test_a_backup_after_the_copy_read_the_pair_stops_the_ship(self):
        (self.rig.fake / 'backup-after-copy').write_text('')
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('changed while this ship copied it (another backup ran)', text(result))
        self.assertEqual(self.copies(), [])


# ---------------------------------------------------------------------------------------------------
# kittrial-f3bu3: what can hit one machine alone.
# ---------------------------------------------------------------------------------------------------

HANDOVER_CLOSED = ('handover between two machines is not released yet (HANDOVER in orc.conf); to bring the office back '
                   'on this machine, use the restore page')


def everything(top):
    """Every path under ``top`` with its kind, size, inode and modification time."""
    found = {}
    for path in [Path(top)] + sorted(Path(top).rglob('*')):
        st = os.lstat(str(path))
        found[str(path)] = (st.st_mode, st.st_size, st.st_ino, st.st_mtime_ns)
    return found


class LockHolder:
    """Another process that holds the orc.lock of ``machine`` until ``release``."""

    def __init__(self, test, machine):
        self.process = subprocess.Popen(['flock', '-x', str(machine.base / 'orc.lock'), 'sh', '-c', 'echo held; read go'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        test.addCleanup(self.release)
        test.assertEqual(self.process.stdout.readline().strip(), b'held')

    def release(self):
        if self.process.poll() is None:
            self.process.communicate(b'go\n', timeout=60)


class HandoverSwitchF3bu3(TakeOverBase):
    """P1: without HANDOVER=on in orc.conf take-over changes nothing, whatever the role and the peer."""

    def setUp(self):
        super().setUp()
        self.p.handover = self.s.handover = None
        (self.s.base / 'orc.lock').unlink()          # taken by the commands of the rig: a refusal makes no new one

    def refused(self, why, said, *args, **conf):
        self.s.conf(PEER='primary', PEER_ORC=str(self.p.here / 'orc.sh'), **conf)
        before, calls = everything(self.s.dir), self.rig.calls()
        result = self.s.run('take-over', *args)
        self.assertNotEqual(result.returncode, 0, '%s: %s' % (why, text(result)))
        self.assertIn(said, result.stderr.decode(), why)
        self.assertEqual(everything(self.s.dir), before, '%s: something changed' % why)
        self.assertEqual(self.rig.calls(), calls, '%s: something was asked or run' % why)

    def test_without_the_line_it_is_off(self):
        self.refused('no HANDOVER line', HANDOVER_CLOSED)

    def test_off_is_off_for_every_role_and_peer(self):
        for role in ('spare 1', 'fenced 3', 'primary 2', None):
            if role:
                self.s.role(role + ' 2026-12-22T00:00:00Z')
            else:
                (self.s.base / 'role').unlink()
            self.refused('role %s' % role, HANDOVER_CLOSED, HANDOVER='off')
        self.s.role('spare 1 2026-12-22T00:00:00Z')
        self.unreachable(self.p)
        self.refused('the peer does not answer', HANDOVER_CLOSED, '--primary-is-off', 'fixture', HANDOVER='off')

    def test_any_other_word_is_refused(self):
        for word in ('yes', 'ON', 'On', '1', 'true', "'on '", "''"):
            self.refused('HANDOVER=%s' % word, 'HANDOVER in orc.conf must be on or off', HANDOVER=word)

    def test_the_environment_does_not_open_it(self):
        self.s.conf(PEER='primary', PEER_ORC=str(self.p.here / 'orc.sh'))
        done = subprocess.run([SH, str(self.s.here / 'orc.sh'), 'take-over'], cwd=str(self.s.here),
                              env=dict(machine_env(self.s), HANDOVER='on'), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120)
        self.assertNotEqual(done.returncode, 0, text(done))
        self.assertIn(HANDOVER_CLOSED, done.stderr.decode())
        self.assertEqual(self.s.role_now(), ['spare', '1'])

    def test_on_opens_it(self):
        self.s.conf(PEER='primary', PEER_ORC=str(self.p.here / 'orc.sh'), HANDOVER='on')
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.s.role_now(), ['primary', '2'])

    def test_a_fresh_orc_conf_says_off_and_the_readme_names_the_switch(self):
        self.assertEqual(dict(heredoc_defaults(ORC.read_text())).get('HANDOVER'), 'off')
        readme = README.read_text()
        for heading in ('## Take-over', '**Failing back,**'):
            section = readme[readme.index(heading):][:900]
            self.assertIn('HANDOVER=on', section, heading)


class ManagedStartF3bu3(TwoMachines):
    """P2: a start removes no admission record but its own."""

    def setUp(self):
        super().setUp()
        self.service_on(self.p)
        self.ga = self.p.base / 'gate.admit'

    def waiting(self):
        """A start that gave orc.lock back and waits for the health of the service (which never says it is up)."""
        kit = self.p.base / 'install' / 'current' / 'kit' / 'office_service.py'
        whole = kit.read_text()
        self.assertEqual(whole.count("print('version=fixture db=%s web=%s' % (db, web))"), 1)
        kit.write_text(whole.replace("print('version=fixture db=%s web=%s' % (db, web))", "print('db=%s web=down' % db)"))
        start = popen(self.p, 'start')
        self.addCleanup(lambda: start.poll() is None and (os.killpg(start.pid, signal.SIGKILL), start.communicate()))
        asked = 'office_service health'
        self.assertTrue(until(lambda: any(line.startswith(asked) for line in self.rig.calls())),
                        'the start never asked for the health')
        return start

    def test_a_start_that_waits_for_the_health_leaves_the_record_of_a_later_start(self):
        start = self.waiting()
        stop = self.p.run('stop')
        self.assertEqual(stop.returncode, 0, text(stop))
        self.ga.write_text('4242 1\n')               # as a later start leaves it
        rc, out, err = finish(start)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn('the service stopped at once', err)
        self.assertEqual(read(self.ga), '4242 1\n', 'the first start removed the record of a later start')

    def test_a_signal_in_that_wait_leaves_the_record_too(self):
        start = self.waiting()
        self.ga.write_text('4242 1\n')
        os.kill(start.pid, signal.SIGTERM)
        finish(start)
        self.assertEqual(read(self.ga), '4242 1\n', 'the interrupted start removed the record of a later start')

    def test_a_stale_record_that_cannot_be_removed_ends_the_start(self):
        self.ga.mkdir()                              # rm -f does not remove a folder
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('cannot be removed: nothing started', result.stderr.decode())
        self.assertFalse(self.p.is_running())
        self.assertFalse(any(line.startswith(('ssh ', 'systemctl --user start')) for line in self.rig.calls()[-5:]),
                         self.rig.calls()[-5:])


FAKE_RELEASE = r"""
import fcntl, os, sys
from pathlib import Path
root = Path(sys.argv[sys.argv.index('--install-root') + 1])
with open(root.parent / 'orc.lock', 'a') as lock, open(Path(os.environ['FAKE_DIR']) / 'lock.log', 'a') as log:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        log.write(sys.argv[1] + ' free\n')
    except OSError:
        log.write(sys.argv[1] + ' held\n')
if sys.argv[1] == 'install':
    (root / 'aside').rename(root / 'current')
"""


class OneLockF3bu3(TwoMachines):
    """P3: setup, project, finish and unstick hold orc.lock from their first look at the state."""

    def setUp(self):
        super().setUp()
        (self.rig.fake / 'operators').write_text('coord\n')

    def lock_log(self):
        return read(self.rig.fake / 'lock.log').splitlines()

    def waits(self, *args):
        """``args`` run while another command holds orc.lock: it must wait, and have said and done nothing."""
        self.holder = LockHolder(self, self.p)
        calls = self.rig.calls()
        process = popen(self.p, *args)
        self.addCleanup(lambda: process.poll() is None and (os.killpg(process.pid, signal.SIGKILL), process.communicate()))
        until(lambda: process.poll() is not None or waits_for_the_lock(process))
        if process.poll() is not None:
            self.fail('%s did not wait for orc.lock: %r' % (args[0], finish(process)))
        self.assertEqual([c for c in self.rig.calls()[len(calls):]], [], '%s looked before it had the lock' % args[0])
        return process

    def project_command(self, command, kit_command, said):
        self.p.service_running()
        process = self.waits(command, 'gamma')
        (self.p.home / '.fake-systemd-active').unlink()       # the holder of the lock stops the service
        self.holder.release()
        rc, out, err = finish(process)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn('start the service first', err, '%s went on with what it saw before it had the lock' % command)
        self.assertEqual(self.lock_log(), [])
        (self.p.home / '.fake-systemd-active').write_text('')
        result = self.p.run(command, 'gamma')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn(said, text(result))
        self.assertEqual(self.lock_log(), [kit_command + ' held'])

    def test_project(self):
        self.project_command('project', 'add-project', 'PROJECT gamma CREATED')

    def test_finish(self):
        self.project_command('finish', 'finish-project', 'PROJECT gamma FINISHED')

    def test_unstick(self):
        self.project_command('unstick', 'remove-creation', 'CREATION OF gamma SET ASIDE')

    def test_setup(self):
        (self.p.here / 'orchestra-office-fixture-1.tar.gz').write_bytes(b'fixture')
        (self.p.here / 'orchestra-office-fixture-1.tar.gz.sha256').write_text('0' * 64 + '  fixture\n')
        (self.p.here / 'office_release.py').write_text(FAKE_RELEASE)
        write_exec(self.p.base / 'runtime' / 'bin' / 'bd', '#!/bin/sh\nexit 0\n')
        install = self.p.base / 'install'
        process = self.waits('setup')
        self.assertEqual(self.lock_log(), [])
        (install / 'current').rename(install / 'aside')       # what is installed changes while the lock is held
        self.holder.release()
        rc, out, err = finish(process)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn('already installed', out, 'setup went on with what it saw before it had the lock')
        self.assertIn('SETUP DONE', out)
        self.assertEqual(self.lock_log(), ['install held', 'verify held'])


# Put before the text of HELPER_PY: os.write to a file (never to a pipe or a terminal) takes at most 3 bytes, and
# after %(after)d such writes it does %(then)s.
SHORT_WRITES = """import os as _o, stat as _s
_write, _count = _o.write, [0]
def _short(fd, data):
    if not _s.S_ISREG(_o.fstat(fd).st_mode):
        return _write(fd, data)
    _count[0] += 1
    if _count[0] > %(after)d:
        %(then)s
    return _write(fd, bytes(data)[:3])
_o.write = _short
"""
NO_SPACE = "raise OSError(28, 'No space left on device')"
TAKES_NOTHING = 'return 0'
ONLY_SHORT = SHORT_WRITES % {'after': 10 ** 6, 'then': 'pass'}


class WholeRecordsF3bu3(TwoMachines):
    """P4: a record is published whole or not at all."""

    def helper(self, prelude, path, *args, data=b'a new record of some length\n'):
        return subprocess.run([sys.executable, '-I', '-c', prelude + helper_text(self.p.here / 'orc.sh'), 'write',
                               str(path)] + list(args), input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=60)

    def prelude_for(self, step, prelude, machine=None):
        """The orc.sh of ``machine`` (the primary) runs every  helper STEP  with ``prelude`` before it."""
        script = (machine or self.p).here / 'orc.sh'
        whole = script.read_text()
        old = '\nhelper() { "$HPY" -I -c "$HELPER_PY" "$@"; }\n'
        self.assertEqual(whole.count(old), 1)
        folder = self.rig.top / 'prelude'
        folder.write_text(prelude)
        script.write_text(whole.replace(old, '\nhelper() { if [ "$1" = %s ]; then "$HPY" -I -c "$(cat %s)\n$HELPER_PY" "$@"; '
                                             'else "$HPY" -I -c "$HELPER_PY" "$@"; fi; }\n' % (step, shlex_quote(str(folder)))))

    def prelude_for_writes(self, prelude):
        WholeRecordsF3bu3.prelude_for(self, 'write', prelude)      # (a class that borrows this one needs no other)

    def one_sentence(self, done):
        err = done.stderr.decode()
        self.assertEqual(done.returncode, 1, err)
        self.assertNotIn('Traceback', err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertRegex(err, r'^orc: could not write ')

    def test_short_writes_are_continued_to_the_last_byte(self):
        for mode in ('create', 'replace'):
            path = self.rig.top / ('record-' + mode)
            done = self.helper(ONLY_SHORT, path, mode)
            self.assertEqual(done.returncode, 0, done.stderr.decode())
            self.assertEqual(path.read_bytes(), b'a new record of some length\n', mode)

    def test_a_write_that_fails_or_takes_nothing_leaves_the_old_record_and_no_temporary_file(self):
        folder = self.rig.top / 'records'
        folder.mkdir()
        old, absent = folder / 'old', folder / 'absent'
        old.write_bytes(b'the record that was there\n')
        for then in (NO_SPACE, TAKES_NOTHING):
            for after in (0, 2):
                prelude = SHORT_WRITES % {'after': after, 'then': then}
                self.one_sentence(self.helper(prelude, old, 'replace'))
                self.one_sentence(self.helper(prelude, absent, 'create'))
                self.assertEqual(old.read_bytes(), b'the record that was there\n')
                self.assertEqual(os.listdir(str(folder)), ['old'], '%s after %d' % (then, after))

    @unittest.skipIf(root_here(), 'root writes into a read-only folder')
    def test_a_folder_that_cannot_be_written_gives_one_sentence(self):
        folder = self.rig.top / 'closed'
        folder.mkdir(mode=0o500)
        self.one_sentence(self.helper('', folder / 'record', 'replace'))

    def test_the_role_marker_and_the_admission_record_survive_short_writes(self):
        self.prelude_for_writes(ONLY_SHORT)
        (self.p.base / 'role').unlink()
        result = self.p.run('role', 'primary')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertRegex(read(self.p.base / 'role'), r'^primary 1 [0-9T:-]+Z\n$')
        self.service_on(self.p)
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertNotIn('does not count', read(self.p.base / 'logs' / 'role.log'))

    def test_a_role_marker_that_cannot_be_written_whole_is_not_published(self):
        self.prelude_for_writes(SHORT_WRITES % {'after': 2, 'then': NO_SPACE})
        before = read(self.p.base / 'role')
        result = self.p.run('fence', '5')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertEqual(read(self.p.base / 'role'), before)
        self.assertNotIn('Traceback', text(result))
        self.assertEqual([n for n in os.listdir(str(self.p.base)) if '.tmp-' in n], [])

    def test_an_admission_record_that_cannot_be_written_whole_is_not_published(self):
        self.service_on(self.p)
        self.prelude_for_writes(SHORT_WRITES % {'after': 1, 'then': NO_SPACE})
        calls = len(self.rig.calls())
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not write %s' % (self.p.base / 'gate.admit'), text(result))
        self.assertNotIn('Traceback', text(result))
        self.assertFalse(self.p.is_running())
        self.assertEqual([c for c in self.rig.calls()[calls:] if c.startswith('systemctl --user start')], [])
        self.assertEqual([n for n in os.listdir(str(self.p.base)) if n.startswith('gate.admit')], [])


class StopAfterPortChangeF3bu3(TwoMachines):
    """P5: stop ends the background service also after PORT was changed in orc.conf."""

    def change_port(self, port):
        conf = self.p.here / 'orc.conf'
        self.assertEqual(conf.read_text().count('\nPORT=7443\n'), 1)
        conf.write_text(conf.read_text().replace('\nPORT=7443\n', '\nPORT=%s\n' % port))

    def test_stop_ends_the_service_that_was_started_on_the_old_port(self):
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        pid = run_pids(self.rig, self.p.base / 'runtime')[0]
        self.addCleanup(SlowChild.end, pid)
        self.change_port(7555)
        self.assertIn('service=running', text(self.p.run('role')))
        result = self.p.run('stop')
        self.assertFalse(alive(pid), 'stop left the service: %s' % text(result))
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn('STOPPED', text(result))

    def process(self, **changed):
        """A process with the arguments of the service, but for the words in ``changed``; it holds no lock."""
        words = {'--root': str(self.p.base / 'runtime'), '--logs': str(self.p.base / 'logs'),
                 '--config': str(self.p.base / 'office.json'), '--port': '7555', '--stop-seconds': '5'}
        words.update({'--' + key.replace('_', '-'): value for key, value in changed.items()})
        program = self.p.base / 'install' / 'current' / 'kit' / 'office_service.py'
        program.write_text('import time\nprint("up", flush=True)\ntime.sleep(120)\n')
        found = subprocess.Popen([sys.executable, str(program), 'run'] + [w for pair in words.items() for w in pair],
                                 stdout=subprocess.PIPE)
        self.addCleanup(lambda: (found.kill(), found.communicate()))
        self.assertEqual(found.stdout.readline().strip(), b'up')
        (self.p.base / 'service.pid').write_text('%d\n' % found.pid)
        return found

    def test_everything_but_the_port_must_still_match(self):
        for changed in ({'root': '/elsewhere'}, {'logs': '/elsewhere'}, {'config': '/elsewhere'}, {'port': '7443x'},
                        {'port': 'any'}, {'port': ''}, {'stop_seconds': '6'}):
            decoy = self.process(**changed)
            self.p.run('stop')
            self.assertIsNone(decoy.poll(), 'a process with another %s was signalled' % changed)
        named = self.process()                       # the control: only the port differs
        self.p.run('stop')
        self.assertTrue(until(lambda: named.poll() is not None, 10), 'the service was not signalled')

    def test_the_check_of_the_running_runtime_still_asks_for_the_exact_port(self):
        found = self.process()
        words = [sys.executable, '-I', '-c', helper_text(self.p.here / 'orc.sh'), 'argv', str(found.pid)]
        with open('/proc/%d/cmdline' % found.pid) as handle:
            argv = handle.read().split('\0')[1:-1]
        self.assertEqual(subprocess.run(words + argv).returncode, 0)
        self.assertEqual(subprocess.run(words + ['7443' if w == '7555' else w for w in argv]).returncode, 1)
        ok = ORC.read_text()
        ok = ok[ok.index('\nruntime_ok() {'):]
        self.assertIn('--port "$PORT" --stop-seconds 5', ok[:ok.index('\n}\n')])


@unittest.skipIf(root_here(), 'root enters every folder')
class CannotLookF3bu3(TwoMachines):
    """P6: a folder that cannot be looked into is never taken for a stopped service."""

    shut = None

    def tearDown(self):
        if self.shut:
            os.chmod(str(self.shut), 0o700)          # before the rig is removed
        super().tearDown()

    def closed(self, folder):
        self.shut = folder
        os.chmod(str(folder), 0o600)

    def looks(self):
        """What rt_lock, child_lock, the lock of the warm-up child and svc_state say."""
        whole = (self.p.here / 'orc.sh').read_text()
        head = whole[:whole.index('\ncase "$1" in\nsetup)')]
        probe = self.p.here / 'probe.sh'
        probe.write_text(head + '\necho "$(rt_lock) $(child_lock) $(child_lock "$WARMF") $(svc_state)"\n')
        done = subprocess.run([SH, str(probe)], cwd=str(self.p.here), env=machine_env(self.p), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        return done.stdout.decode().split()

    def test_nothing_there_is_free(self):
        self.assertEqual(self.looks(), ['free', 'free', 'free', 'stopped'])
        (self.p.base / 'runtime').rmdir()
        self.assertEqual(self.looks(), ['free', 'free', 'free', 'stopped'])
        self.p.base.rename(self.p.home / 'aside')    # before the first setup there is no BASE at all
        self.assertEqual(self.looks(), ['free', 'free', 'free', 'stopped'])

    def test_a_runtime_that_cannot_be_entered_is_unknown(self):
        self.closed(self.p.base / 'runtime')
        self.assertEqual(self.looks(), ['unknown', 'free', 'free', 'unknown'])
        self.assertIn('service=unknown', text(self.p.run('role')))
        for command in (('stop',), ('fence', '5')):
            result = self.p.run(*command)
            self.assertNotEqual(result.returncode, 0, text(result))
            self.assertNotRegex(text(result), r'not running|STOPPED\n|stopped \(confirmed\)')

    def test_a_base_that_cannot_be_entered_is_unknown(self):
        self.closed(self.p.base)
        self.assertEqual(self.looks(), ['unknown'] * 4)

    def test_a_folder_above_base_that_cannot_be_entered_is_unknown(self):
        inner = self.p.home / 'closed'
        inner.mkdir()
        conf = self.p.here / 'orc.conf'
        conf.write_text(conf.read_text().replace('BASE=%s\n' % self.p.base, 'BASE=%s/none/office\n' % inner))
        self.assertEqual(self.looks(), ['free', 'free', 'free', 'stopped'])
        self.closed(inner)
        self.assertEqual(self.looks(), ['unknown'] * 4)


class MarkerDecidesF3bu3(TwoMachines):
    """P7: a role that was written is reported as written although its log line failed."""

    def written(self, result, role):
        self.assertEqual(self.p.role_now(), role)
        self.assertEqual(result.returncode, 0, text(result))
        self.assertNotIn('could not write the role marker', text(result))
        self.assertRegex(result.stderr.decode(), r'WARNING: the role is %s \(epoch %s\), but its line in \S*role\.log' % tuple(role))

    @unittest.skipIf(root_here(), 'root writes into a read-only folder')
    def test_role_with_a_log_folder_that_cannot_be_written(self):
        (self.p.base / 'role').unlink()
        os.chmod(str(self.p.base / 'logs'), 0o500)
        try:
            result = self.p.run('role', 'primary')
        finally:
            os.chmod(str(self.p.base / 'logs'), 0o700)
        self.written(result, ['primary', '1'])
        self.assertIn('ROLE primary', result.stdout.decode())

    def test_role_with_a_file_where_the_log_folder_should_be(self):
        (self.p.base / 'role').unlink()
        (self.p.base / 'logs').rmdir()
        (self.p.base / 'logs').write_text('')
        self.written(self.p.run('role', 'primary'), ['primary', '1'])

    def test_a_fence_still_stops_the_service_and_acknowledges(self):
        self.p.service_running()
        (self.p.base / 'logs' / 'role.log').mkdir()
        result = self.p.run('fence', '5')
        self.written(result, ['fenced', '5'])
        self.assertEqual(result.stdout.decode(), ACK % 5 + '\n')
        self.assertFalse(self.p.is_running())


class TimerFilesF3bu3(TwoMachines):
    """P8: a timer whose file could not be written is never reported as on; nor a refused disable as off."""

    def setUp(self):
        super().setUp()
        self.units = self.p.home / '.config' / 'systemd' / 'user'
        self.name = 'orchestra-office-ship'

    def failed(self, result, said):
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn(said, text(result))
        self.assertNotRegex(text(result), r'TIMER O(N|FF)')

    def test_each_unit_file_that_cannot_be_written(self):
        for ending in ('.service', '.timer'):
            blocked = self.units / (self.name + ending)
            blocked.mkdir(parents=True)
            self.failed(self.p.run('timer', 'on'), 'could not write %s' % blocked)
            self.assertFalse(enabled(self.p, self.name + '.timer'), ending)
            blocked.rmdir()

    def test_a_unit_file_that_is_written_in_part_is_not_published(self):
        self.assertEqual(self.p.run('timer', 'on').returncode, 0)
        before = {n: read(self.units / (self.name + n)) for n in ('.service', '.timer')}
        WholeRecordsF3bu3.prelude_for_writes(self, SHORT_WRITES % {'after': 2, 'then': NO_SPACE})
        self.failed(self.p.run('timer', 'on'), 'could not write %s' % (self.units / (self.name + '.service')))
        self.assertEqual({n: read(self.units / (self.name + n)) for n in before}, before)

    def test_a_reload_that_fails_when_the_timer_is_turned_on(self):
        systemd_flag(self.p, 'reload-fail')
        self.failed(self.p.run('timer', 'on'), 'systemd did not accept')

    def test_a_reload_that_fails_when_the_timer_is_turned_off(self):
        self.assertEqual(self.p.run('timer', 'on').returncode, 0)
        systemd_flag(self.p, 'reload-fail')
        self.failed(self.p.run('timer', 'off'), 'systemd did not reload')

    def test_a_disable_that_systemd_refuses_keeps_the_name_of_the_file(self):
        self.assertEqual(self.p.run('timer', 'on').returncode, 0)
        systemd_flag(self.p, 'disable-fail')
        self.failed(self.p.run('timer', 'off'), 'systemd could not disable %s.timer' % self.name)
        self.assertTrue((self.units / (self.name + '.timer')).is_file())
        self.assertFalse((self.units / (self.name + '.timer.off')).exists())
        (self.p.home / '.fake-systemd-disable-fail').unlink()
        result = self.p.run('timer', 'off')          # and it can be tried again
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse(enabled(self.p, self.name + '.timer'))


class ShipBoundsF3bu3(ShipRig):
    """P9: ship reads no record of the web state or the copy before its size was checked. The bound of the script under
    test is made small, and the records are padded with spaces: valid, so what reads them unbounded goes on."""
    BOUND = 65536

    def setUp(self):
        super().setUp()
        script = self.p.here / 'orc.sh'
        whole = script.read_text()
        self.assertEqual(whole.count('\nWEB_MAX = 1024 * 1024 * 1024\n'), 1)
        script.write_text(whole.replace('\nWEB_MAX = 1024 * 1024 * 1024\n', '\nWEB_MAX = %d\n' % self.BOUND))

    def refused(self, name, never):
        calls = len(self.rig.calls())
        result = self.ship()
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('%s is larger than %d bytes' % (name, self.BOUND), text(result))
        self.assertIn('NOT SHIPPED', text(result))
        self.assertEqual(self.copies(), [])
        self.assertEqual([c for c in self.rig.calls()[calls:] if never in c], [], 'read before its size was checked')

    def test_a_ship_within_the_bound(self):
        self.assertEqual(self.ship().returncode, 0)

    def test_the_last_status_record_is_checked_before_the_backup_reads_it(self):
        backups = self.p.base / 'runtime' / 'backups'
        backups.mkdir()
        (backups / 'backup-status.json').write_text('{}' + ' ' * self.BOUND)
        self.refused('backup-status.json', ' backup --all')

    def test_the_new_status_record_is_checked_before_backup_status_reads_it(self):
        (self.rig.fake / 'status-padding').write_text(str(self.BOUND))
        self.refused('backup-status.json', ' backup-status ')

    def test_the_record_of_the_copy_run_is_checked_before_ship_reads_it(self):
        (self.rig.fake / 'run-padding').write_text(str(self.BOUND))
        self.refused('backup-copy-run.json', ' never ')
        self.assertEqual(os.listdir(str(self.p.base / 'ship')), [])

    def test_the_readme_forbids_a_backup_by_hand_during_a_ship(self):
        readme = README.read_text()
        section = readme[readme.index('## Shipping copies'):readme.index('## Timers')]
        self.assertRegex(section, r'While a ship runs, nobody starts `admin\.py backup` by hand')


class RightTodayF3bu3(TwoMachines):
    """C-R4-12: two rules that held already and had no test of their own."""

    def test_an_admission_in_a_base_of_another_user_is_refused_for_its_owner_alone(self):
        # The control first: the same call admits. Then only the owner of BASE differs (its mode is 0700).
        self.service_on(self.p)
        hold = StartHold(self.rig)
        start = popen(self.p, 'start')
        self.assertTrue(hold.wait(), 'the start never reached systemctl start')
        try:
            words = ['admit', str(self.p.base / 'gate.admit'), str(self.p.base / 'orc.lock'), str(self.p.here / 'orc.sh')]
            prelude = (OTHER_OWNER_PRELUDE % str(self.p.base)).replace('_real = _o.fstat', '_real = _o.lstat') \
                .replace('_o.fstat = _fstat', '_o.lstat = _fstat')
            found = [subprocess.run([sys.executable, '-I', '-c', before + helper_text(self.p.here / 'orc.sh')] + words,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
                     for before in ('', prelude)]
        finally:
            hold.release()
            finish(start)
        self.assertEqual([f.returncode for f in found], [0, 1], [f.stdout for f in found])
        self.assertIn('is not a folder of this user that only this user can write (owner %d, mode 700)'
                      % (os.geteuid() + 1), found[1].stdout.decode())

    def test_stop_while_systemd_does_not_answer_says_so_and_stops_nothing(self):
        self.service_on(self.p)
        self.assertEqual(self.p.run('start').returncode, 0)
        pid = run_pids(self.rig, self.p.base / 'runtime')[0]
        self.addCleanup(SlowChild.end, pid)
        systemd_flag(self.p, 'unknown')
        calls = len(self.rig.calls())
        result = self.p.run('stop')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('systemd did not answer', result.stderr.decode())
        self.assertIn('nothing was stopped', result.stderr.decode())
        self.assertTrue(alive(pid), 'the service was stopped')
        self.assertEqual([c for c in self.rig.calls()[calls:] if ' stop ' in c], [])


# Put before the text of HELPER_PY: the sync of a folder fails, for the records whose path ends with %r.
FOLDER_SYNC_FAILS = """import os as _o, stat as _st, sys as _sy
_sync = _o.fsync
def _fsync(fd):
    if _st.S_ISDIR(_o.fstat(fd).st_mode) and _sy.argv[2].endswith(%r):
        raise OSError(5, 'Input/output error')
    return _sync(fd)
_o.fsync = _fsync
"""
# The clean-up fails: a temporary file cannot be removed.
UNLINK_FAILS = """import os as _o
_unlink = _o.unlink
def _un(path, **more):
    if '.tmp-' in str(path):
        raise OSError(30, 'Read-only file system')
    return _unlink(path, **more)
_o.unlink = _un
"""
# The record cannot take its name, in either mode.
PUBLISH_FAILS = """import os as _o
def _no(*names, **more):
    raise OSError(5, 'Input/output error')
_o.rename = _o.link = _no
"""
# Closing fails, after the descriptor is gone: that of the file that is written, or that of its folder.
CLOSE_FAILS = """import os as _o, stat as _sc
_close = _o.close
def _cl(fd):
    kind = _sc.%s(_o.fstat(fd).st_mode)
    _close(fd)
    if kind:
        raise OSError(122, 'Disk quota exceeded')
_o.close = _cl
"""
FILE_SYNC_FAILS = """import os as _o, stat as _sf
_syncf = _o.fsync
def _fs(fd):
    if _sf.S_ISREG(_o.fstat(fd).st_mode):
        raise OSError(5, 'Input/output error')
    return _syncf(fd)
_o.fsync = _fs
"""
WRITTEN_NOT_SYNCED = 8            # the exit code of  helper write  for a record that is there and may not be on disk


class OneMachine(TwoMachines):
    """An installation of one machine, with the fault preludes of WholeRecordsF3bu3."""
    helper = WholeRecordsF3bu3.helper
    prelude_for = WholeRecordsF3bu3.prelude_for

    def setUp(self):
        super().setUp()
        self.p.conf(SINGLE_MACHINE='yes')

    def leftovers(self):
        return sorted(n for n in os.listdir(str(self.p.base)) if '.tmp-' in n or n.startswith('gate.admit'))

    def systemd_starts(self, since):
        return [c for c in self.rig.calls()[since:] if c.startswith('systemctl --user start')]


class BaseOthersCanWriteF3bu4(OneMachine):
    """P1: a start under systemd whose BASE others can write is refused before systemd is asked."""

    def mode(self):
        return stat.S_IMODE(os.stat(str(self.p.base)).st_mode)

    def test_it_is_refused_at_once_and_starts_after_the_command_it_names(self):
        self.service_on(self.p)
        for mode in (0o770, 0o775):
            os.chmod(str(self.p.base), mode)
            calls, began = len(self.rig.calls()), time.time()
            result = self.p.run('start')
            took = time.time() - began
            err = result.stderr.decode()
            self.assertNotEqual(result.returncode, 0, text(result))
            self.assertLess(took, 5, err)
            self.assertEqual(self.systemd_starts(calls), [], 'systemd was asked')
            self.assertIn('%s is not a folder of this user that only this user can write (owner %d, mode %03o)'
                          % (self.p.base, os.geteuid(), mode), err)
            command = re.search(r"Run  (chmod go-w \S+)  ", err)
            self.assertTrue(command, err)
            self.assertEqual(self.mode(), mode, 'start changed the mode itself')
            self.assertEqual(self.leftovers(), [])
            subprocess.run(['sh', '-c', command.group(1)], check=True)
            self.assertEqual(self.mode(), mode & ~0o022)
            result = self.p.run('start')
            self.assertEqual(result.returncode, 0, text(result))
            self.assertTrue(self.p.is_running())
            self.assertEqual(self.p.run('stop').returncode, 0)

    def test_a_base_others_can_only_read_starts(self):
        self.service_on(self.p)
        os.chmod(str(self.p.base), 0o750)
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.p.is_running())
        self.assertEqual(self.p.run('stop').returncode, 0)

    def test_a_background_start_goes_on_as_before(self):
        os.chmod(str(self.p.base), 0o770)
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.p.run('stop').returncode, 0)
        self.assertEqual(self.mode(), 0o770)

    def test_a_base_of_another_user_is_refused_without_the_chmod_that_would_not_help(self):
        self.service_on(self.p)
        self.prelude_for('admit-base', (OTHER_OWNER_PRELUDE % str(self.p.base)).replace('_real = _o.fstat', '_real = _o.lstat')
                         .replace('_o.fstat = _fstat', '_o.lstat = _fstat'))
        calls = len(self.rig.calls())
        result = self.p.run('start')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('(owner %d, mode 700)' % (os.geteuid() + 1), result.stderr.decode())
        self.assertNotIn('chmod', result.stderr.decode())
        self.assertEqual(self.systemd_starts(calls), [])

    def test_the_readme_says_who_may_write_base(self):
        readme = README.read_text()
        settings = readme[readme.index('## Settings'):readme.index('## Shipping copies')]
        self.assertRegex(settings, r'`BASE`[^\n]* must be writable by its own account only')


class WrittenNotSyncedF3bu4(OneMachine):
    """P2, P3: a record that is published, and only the sync of its folder failed, counts as written; nothing says that
    it is on disk."""

    def sync_fails(self, name):
        self.prelude_for('write', FOLDER_SYNC_FAILS % name)

    def test_the_helper_has_an_exit_code_of_its_own_for_it(self):
        for mode in ('create', 'replace'):
            path = self.rig.top / ('record-' + mode)
            done = self.helper(FOLDER_SYNC_FAILS % path.name, path, mode)
            self.assertEqual(done.returncode, WRITTEN_NOT_SYNCED, done.stderr.decode())
            self.assertEqual(path.read_bytes(), b'a new record of some length\n')
            self.assertEqual(done.stderr.decode(), 'orc: %s is written, but its folder could not be synced '
                                                   '(Input/output error)\n' % path)

    def test_role_says_the_role_and_warns(self):
        self.sync_fails('/role')
        for role in ('primary', 'spare'):
            (self.p.base / 'role').unlink()
            result = self.p.run('role', role)
            self.assertEqual(result.returncode, 0, text(result))
            self.assertEqual(result.stdout.decode(), 'orc: ROLE %s\n' % role)
            self.assertRegex(result.stderr.decode(), r'WARNING: the role is %s \(epoch 1\), .*power cut' % role)
            self.assertNotIn('could not write', text(result))
            self.assertEqual(self.p.role_now(), [role, '1'])
            self.assertIn('role %s epoch 1: set by hand' % role, read(self.p.base / 'logs' / 'role.log'))

    def test_role_with_a_marker_that_is_not_written_still_fails(self):
        (self.p.base / 'role').unlink()
        self.prelude_for('write', PUBLISH_FAILS)
        result = self.p.run('role', 'primary')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not write the role marker', result.stderr.decode())
        self.assertNotIn('ROLE primary', text(result))
        self.assertIsNone(self.p.role_now())

    def fence_a_running_service(self):
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(serving(self.p.base / 'runtime'))
        self.sync_fails('/role')
        result = self.p.run('fence', '5')
        self.assertFalse(serving(self.p.base / 'runtime'), 'the service still runs: %s' % text(result))
        self.assertEqual(self.p.role_now(), ['fenced', '5'])
        self.assertNotIn('NOT fenced', text(result))
        self.assertEqual(result.returncode, 1, text(result))
        self.assertEqual(result.stdout.decode(), '', 'fence acknowledged')
        self.assertNotIn('FENCED', text(result))
        self.assertIn('marked fenced at epoch 5, service stopped, not confirmed on disk', result.stderr.decode())

    def test_fence_stops_a_service_under_systemd_and_does_not_acknowledge(self):
        self.service_on(self.p)
        self.fence_a_running_service()
        self.assertFalse(self.p.is_running())

    def test_fence_stops_a_background_service_and_does_not_acknowledge(self):
        self.fence_a_running_service()

    def test_fence_whose_stop_fails_too_says_that_the_service_runs(self):
        self.p.service_running()
        systemd_flag(self.p, 'stop-fail')
        self.sync_fails('/role')
        result = self.p.run('fence', '5')
        self.assertEqual(result.returncode, 1, text(result))
        self.assertIn('FENCE INCOMPLETE: marked fenced at epoch 5, but the service is still running', result.stderr.decode())
        self.assertNotIn('service stopped', text(result))
        self.assertEqual(result.stdout.decode(), '')

    def test_a_machine_that_fences_itself_goes_on_to_stop(self):
        self.p.conf(PEER='spare', PEER_ORC=str(self.s.here / 'orc.sh'))
        self.s.role('primary 5 2026-12-22T00:00:00Z')
        self.p.service_running()
        self.sync_fails('/role')
        result = self.p.run('ship')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertFalse(self.p.is_running(), 'the service still runs: %s' % text(result))
        self.assertEqual(self.p.role_now(), ['fenced', '5'])
        self.assertIn('this one is stopped and fenced', result.stderr.decode())
        self.assertRegex(result.stderr.decode(), r'WARNING: the role is fenced \(epoch 5\), .*power cut')

    def test_a_start_under_systemd_goes_on_with_its_admission_record(self):
        self.service_on(self.p)
        self.sync_fails('/gate.admit')
        result = self.p.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.p.is_running())
        self.assertEqual(self.leftovers(), [])
        self.assertNotIn('does not count', read(self.p.base / 'logs' / 'role.log'))
        self.assertEqual(self.p.run('stop').returncode, 0)

    def test_a_timer_file_that_is_not_synced_still_fails(self):
        self.sync_fails('.timer')
        result = self.p.run('timer', 'on')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not write', text(result))
        self.assertFalse(enabled(self.p, 'orchestra-office-ship.timer'))


class TakeOverNotSyncedF3bu4(TakeOverBase):
    """The journal, the promotion, the way back and recover take a record that is not synced for a failed one."""
    prelude_for = WholeRecordsF3bu3.prelude_for

    def test_the_journal(self):
        self.prelude_for('write', FOLDER_SYNC_FAILS % '/take-over.journal', self.s)
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('Nothing was changed', result.stderr.decode())
        self.assertEqual(tree(self.s.base / 'runtime'), self.original_runtime)
        self.assertEqual(self.s.role_now(), ['spare', '1'])

    def test_the_promotion_the_way_back_and_recover(self):
        script = self.s.here / 'orc.sh'
        whole = script.read_text()
        self.prelude_for('write', FOLDER_SYNC_FAILS % '/role', self.s)
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('TAKE-OVER FAILED', result.stderr.decode())
        self.assertIn('could not be set back to spare', result.stderr.decode())
        self.assertFalse(self.s.is_running())
        journal = self.s.base / 'take-over.journal'
        self.assertTrue(journal.is_file())
        result = self.s.run('recover')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('could not be written', result.stderr.decode())
        self.assertTrue(journal.is_file())
        script.write_text(whole)
        result = self.s.run('recover')
        self.assertEqual(result.returncode, 0, text(result))
        self.assert_left_as_spare('2')


class CleanUpFailsF3bu4(OneMachine):
    """P4: a write whose clean-up fails too ends with one sentence that names what is left."""

    def left(self, folder, record):
        names = [n for n in os.listdir(str(folder)) if n.startswith(record + '.tmp-')]
        self.assertEqual(len(names), 1, names)
        return str(folder / names[0])

    def test_a_record_that_is_not_written(self):
        first = {PUBLISH_FAILS: 'Input/output error',
                 SHORT_WRITES % {'after': 2, 'then': NO_SPACE}: 'No space left on device'}
        for number, (fault, reason) in enumerate(sorted(first.items())):
            for mode in ('create', 'replace'):
                folder = self.rig.top / ('records-%d-%s' % (number, mode))
                folder.mkdir()
                path = folder / 'record'
                if mode == 'replace':
                    path.write_bytes(b'the record that was there\n')
                done = self.helper(fault + UNLINK_FAILS, path, mode)
                err = done.stderr.decode()
                self.assertNotIn('Traceback', err)
                self.assertEqual(done.returncode, 1, err)
                self.assertEqual(err, 'orc: could not write %s (%s); %s is left (Read-only file system)\n'
                                 % (path, reason, self.left(folder, 'record')))
                self.assertEqual(path.read_bytes() if mode == 'replace' else path.exists(),
                                 b'the record that was there\n' if mode == 'replace' else False)

    def test_the_first_error_is_told_when_closing_fails_too(self):
        close = CLOSE_FAILS % 'S_ISREG'
        for number, (fault, reason) in enumerate((
                (SHORT_WRITES % {'after': 2, 'then': NO_SPACE}, 'No space left on device'),
                (FILE_SYNC_FAILS, 'Input/output error'), ('', 'Disk quota exceeded'))):
            for mode in ('create', 'replace'):
                for clean in (True, False):
                    with self.subTest(reason=reason, mode=mode, clean=clean):
                        folder = self.rig.top / ('closed-%d-%s-%s' % (number, mode, clean))
                        folder.mkdir()
                        path = folder / 'record'
                        if mode == 'replace':
                            path.write_bytes(b'the record that was there\n')
                        done = self.helper(fault + close + ('' if clean else UNLINK_FAILS), path, mode)
                        err = done.stderr.decode()
                        self.assertEqual(done.returncode, 1, err)
                        left = '' if clean else '; %s is left (Read-only file system)' % self.left(folder, 'record')
                        self.assertEqual(err, 'orc: could not write %s (%s)%s\n' % (path, reason, left))
                        self.assertEqual(sorted(os.listdir(str(folder))),
                                         sorted((['record'] if mode == 'replace' else [])
                                                + ([] if clean else [os.path.basename(self.left(folder, 'record'))])))
                        if mode == 'replace':
                            self.assertEqual(path.read_bytes(), b'the record that was there\n')

    def test_a_folder_that_is_synced_and_cannot_be_closed_is_synced(self):
        close = CLOSE_FAILS % 'S_ISDIR'
        for name, fault, code, middle in (('synced', '', 0, ''), ('unsynced', FOLDER_SYNC_FAILS % '/record', WRITTEN_NOT_SYNCED,
                                           'its folder could not be synced (Input/output error)')):
            for mode in ('create', 'replace'):
                with self.subTest(name=name, mode=mode):
                    folder = self.rig.top / ('folder-%s-%s' % (name, mode))
                    folder.mkdir()
                    done = self.helper(fault + close, folder / 'record', mode)
                    err = done.stderr.decode()
                    self.assertEqual(done.returncode, code, err)
                    self.assertIn(middle, err)
                    self.assertEqual(bool(err), bool(middle))
                    self.assertEqual((folder / 'record').read_bytes(), b'a new record of some length\n')

    def test_a_record_that_is_published_by_its_link_is_written(self):
        for name, fault, code, middle in (
                ('synced', '', 0, ''),
                ('unsynced', FOLDER_SYNC_FAILS % '/record', WRITTEN_NOT_SYNCED,
                 ', but its folder could not be synced (Input/output error)')):
            folder = self.rig.top / name
            folder.mkdir()
            path = folder / 'record'
            done = self.helper(fault + UNLINK_FAILS, path, 'create')
            err = done.stderr.decode()
            self.assertNotIn('Traceback', err)
            self.assertEqual(done.returncode, code, err)
            self.assertEqual(path.read_bytes(), b'a new record of some length\n')
            self.assertEqual(err, 'orc: %s is written%s; %s is left (Read-only file system)\n'
                             % (path, middle, self.left(folder, 'record')))

    def test_the_role_marker(self):
        (self.p.base / 'role').unlink()
        self.prelude_for('write', PUBLISH_FAILS + UNLINK_FAILS)
        result = self.p.run('role', 'primary')
        err = result.stderr.decode()
        self.assertNotIn('Traceback', err)
        self.assertNotEqual(result.returncode, 0, err)
        self.assertIn('%s is left (Read-only file system)\n' % self.left(self.p.base, 'role'), err)
        self.assertIn('could not write the role marker', err)
        self.assertIsNone(self.p.role_now())

    def test_the_admission_record(self):
        self.service_on(self.p)
        self.prelude_for('write', PUBLISH_FAILS + UNLINK_FAILS)
        calls = len(self.rig.calls())
        result = self.p.run('start')
        err = result.stderr.decode()
        self.assertNotIn('Traceback', err)
        self.assertNotEqual(result.returncode, 0, err)
        self.assertIn('%s is left (Read-only file system)\n' % self.left(self.p.base, 'gate.admit'), err)
        self.assertEqual(self.systemd_starts(calls), [])
        self.assertFalse(self.p.is_running())


class KilledStartF3bu4(OneMachine):
    """P5: a start that is KILLed while systemd starts the service gives orc.lock back, although systemctl still waits."""

    def test_the_lock_is_free_while_systemctl_waits(self):
        self.service_on(self.p)
        hold = StartHold(self.rig)
        start = popen(self.p, 'start')
        lock = ['flock', '-n', str(self.p.base / 'orc.lock'), 'true']
        try:
            self.assertTrue(hold.wait(), 'the start never reached systemctl start')
            self.assertNotEqual(subprocess.run(lock).returncode, 0, 'the start did not hold orc.lock')
            os.kill(start.pid, signal.SIGKILL)
            start.wait(timeout=30)
            free = until(lambda: subprocess.run(lock).returncode == 0, 5)
            self.assertTrue(any(n.startswith('start-hold.') for n in os.listdir(str(self.rig.fake))), 'systemctl has ended')
            self.assertTrue(free, 'systemctl start holds the orc.lock of a start that is gone')
            hold.release()
            self.assertTrue(until(self.p.is_running, 90), 'the unit never started')
            self.assertEqual(self.p.run('stop').returncode, 0)
        finally:
            if start.poll() is None or not self.p.is_running():
                try:
                    os.killpg(start.pid, signal.SIGKILL)     # what is left of the start: its systemctl
                except ProcessLookupError:
                    pass
            start.communicate(timeout=30)


# CI addendum W-03: the module is imported on Windows, where os.getuid and the rest do not exist. The import must not
# call anything POSIX-only; the whole module then skips with W-01's reason (setUpModule).
WINDOWS_IMPORT = r"""
import os, sys
# The standard library is imported as it would be on any host; then the POSIX-only names go away, as on Windows.
import json, re, shutil, subprocess, tarfile, tempfile, unittest, pathlib, signal, time, io
for name in ('getuid', 'geteuid', 'getgid', 'getegid', 'getgroups', 'getpgid', 'killpg', 'setsid', 'mkfifo', 'fork',
             'getpwuid'):
    if hasattr(os, name):
        delattr(os, name)
WINDOWS_O = {'O_RDONLY', 'O_WRONLY', 'O_RDWR', 'O_APPEND', 'O_CREAT', 'O_EXCL', 'O_TRUNC', 'O_BINARY', 'O_NOINHERIT',
             'O_SHORT_LIVED', 'O_TEMPORARY', 'O_RANDOM', 'O_SEQUENTIAL', 'O_TEXT'}
for name in [n for n in dir(os) if n.startswith('O_') and n not in WINDOWS_O]:
    delattr(os, name)
sys.modules['fcntl'] = None
os.name = 'nt'
# pathlib picks its class from os.name when Path() is called; on real Windows that is WindowsPath and works. Here the
# host's own class stands in for it, so only this module's import-time code is put to the test. The name is read where
# Path.__new__ lives: the module pathlib up to Python 3.12, the module pathlib._local from 3.13 (C-OM3-02), so the
# stand-in goes into each module that holds it, and is checked.
for holder in (pathlib, sys.modules.get('pathlib._local')):
    if holder is not None:
        holder.WindowsPath = pathlib.PosixPath
try:
    made = pathlib.Path('x')
except Exception as error:
    made = error
if not isinstance(made, pathlib.PosixPath):
    print('STAND-IN FAILED: under os.name nt, pathlib.Path() gives %s: %s' % (type(made).__name__, made))
    sys.exit(4)
sys.path.insert(0, sys.argv[1])
stream = io.StringIO()
try:
    suite = unittest.defaultTestLoader.loadTestsFromName('tests.test_office_orc_sh')
except Exception as error:
    print('IMPORT FAILED: %s: %s' % (type(error).__name__, error))
    sys.exit(3)
result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
print('ran=%d skipped=%r errors=%d failures=%d' % (result.testsRun, [r for _, r in result.skipped],
                                                   len(result.errors), len(result.failures)))
"""


class WindowsImportW03(unittest.TestCase):
    """W-03 (CI 51290282632): importing the module on a host without os.getuid, fcntl or POSIX O_* flags works, and
    the module then skips as a whole with W-01's reason."""

    def test_the_module_imports_and_skips_without_posix(self):
        done = subprocess.run([sys.executable, '-I', '-c', WINDOWS_IMPORT, str(KIT)], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=300)
        out = done.stdout.decode(errors='replace')
        self.assertNotIn('IMPORT FAILED', out)
        self.assertEqual(done.returncode, 0, out)
        self.assertIn("ran=0 skipped=['orc.sh needs a POSIX shell (sh) and POSIX tools; this host has none'] "
                      "errors=0 failures=0", out)


# ---------------------------------------------------------------------------------------------------
# kittrial-rzpl: setup can be repeated (P1), the approval rule of orc.conf (P7, P9), the operators of a take-over (P8)
# ---------------------------------------------------------------------------------------------------

FAKE_RELEASE_TOOL = r"""
import os, sys
with open(os.path.join(os.environ['FAKE_DIR'], 'calls.log'), 'a') as log:
    log.write('office_release ' + ' '.join(sys.argv[1:]) + '\n')
"""


def names_of_copy(copy):
    """The complete projects a stored copy lists, in their order."""
    record = json.loads((Path(copy) / 'backup-status.json').read_text())
    return sorted(entry['name'] for entry in record['projects'])


def snapshot(top):
    """Every entry under ``top``: its kind, bytes and inode (a finished data folder must come out the same)."""
    found = {}
    for path in sorted(Path(top).rglob('*')):
        info = path.lstat()
        found[str(path.relative_to(top))] = (info.st_ino, info.st_mode,
                                             path.read_bytes() if path.is_file() and not path.is_symlink() else None)
    return found


def real_tool(machine, before=''):
    """The real office_release.py beside orc.sh; ``before``: what is run in its process first."""
    write_exec(machine.here / 'office_release.py',
               '%simport runpy, sys\nsys.path.insert(0, %r)\nrunpy.run_path(%r, run_name="__main__")\n'
               % (before, str(KIT / 'tools'), str(KIT / 'tools' / 'office_release.py')))


class SetupRig(unittest.TestCase):
    """One machine as setup meets it: the release file beside orc.sh, the release installed, no data folder."""

    def setUp(self):
        self.rig = Rig()
        self.m = self.rig.primary
        (self.m.base / 'runtime').rmdir()
        self.m.conf()
        write_exec(self.m.here / 'office_release.py', FAKE_RELEASE_TOOL)
        (self.m.here / 'orchestra-office-20261226.tar.gz').write_bytes(b'release (fixture)')
        (self.m.here / 'orchestra-office-20261226.tar.gz.sha256').write_text('0' * 64 + '\n')
        self.rt = self.m.base / 'runtime'

    def tearDown(self):
        self.rig.close()

    def prepares(self):
        return [line for line in self.rig.calls() if line.startswith('office_service prepare')]

    def deployment(self):
        return json.loads((self.rt / 'deployment.private.json').read_text())


class SetupAgainRzpl(SetupRig):
    def test_p1_a_second_setup_finishes_a_first_that_stopped_in_prepare(self):
        (self.rig.fake / 'prepare-fail').write_text('')
        first = self.m.run('setup')
        self.assertEqual(first.returncode, 1, text(first))
        self.assertEqual(first.stderr.decode().splitlines(),    # the program has said why, and setup adds nothing
                         ['office-service: %s/bin/bd cannot start: version GLIBC_2.34 not found (fixture)' % self.rt])
        self.assertTrue((self.rt / 'prepare.unfinished').is_file())
        second = self.m.run('setup')
        self.assertEqual(second.returncode, 0, text(second))
        self.assertEqual(len(self.prepares()), 2, 'the second setup did not prepare the data folder again')
        self.assertFalse((self.rt / 'prepare.unfinished').exists())
        self.assertIn('SETUP DONE', text(second))

    def test_r3a3_7_setup_speaks_only_for_a_program_that_a_signal_ended(self):
        killed = 'import os, signal, sys\nif sys.argv[1] == %r:\n    os.kill(os.getpid(), signal.SIGKILL)\n'
        current = self.m.base / 'install' / 'current'
        tool, service = self.m.here / 'office_release.py', current / 'kit' / 'office_service.py'
        for action, what in (('verify', 'the check of the release (office_release.py verify)'),
                             ('prepare', 'the preparation of the data folder (office_service.py prepare)'),
                             ('install', 'the installation (office_release.py install)')):
            with self.subTest(program=action):
                write_exec(tool, killed % action)
                write_exec(service, killed % action)
                if action == 'install':
                    current.rename(current.with_name('aside'))
                result = self.m.run('setup')
                self.assertEqual(result.returncode, 1, text(result))
                ours = [line for line in text(result).splitlines() if 'STOPPED' in line]
                self.assertEqual(ours, ['orc: STOPPED: %s was ended by a signal: run  sh orc.sh setup  again' % what])

    def test_r3a4_9_a_program_that_signal_1_2_or_6_ended_is_named_too(self):
        for number in (1, 2, 6):
            with self.subTest(signal=number):
                write_exec(self.m.here / 'office_release.py',
                           'import os, resource, signal\nresource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n'
                           'signal.signal(%d, signal.SIG_DFL)\nos.kill(os.getpid(), %d)\n' % (number, number))
                result = self.m.run('setup')
                self.assertEqual(result.returncode, 1, text(result))
                self.assertEqual([line for line in text(result).splitlines() if 'STOPPED' in line],
                                 ['orc: STOPPED: the check of the release (office_release.py verify) was ended by a signal: '
                                  'run  sh orc.sh setup  again'])

    def test_r3a3_7_an_installation_that_is_refused_is_said_once(self):
        """The real office_release.py, and a release file that is not the one of its checksum."""
        current = self.m.base / 'install' / 'current'
        current.rename(current.with_name('aside'))
        real_tool(self.m)
        result = self.m.run('setup')
        self.assertEqual((result.returncode, text(result)), (1, 'office-release: Release artifact SHA-256 mismatch\n'))

    def test_p1_setup_prepares_a_finished_data_folder_and_leaves_it_byte_for_byte(self):
        first = self.m.run('setup')
        self.assertEqual(first.returncode, 0, text(first))
        before = snapshot(self.rt)
        again = self.m.run('setup')
        self.assertEqual(again.returncode, 0, text(again))
        self.assertEqual(len(self.prepares()), 2, 'setup did not run prepare on the existing data folder')
        self.assertEqual(snapshot(self.rt), before)

    def test_p7_setup_switches_the_approval_rule_on_after_prepare(self):
        self.m.conf(INDEPENDENT_APPROVAL='on')
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIs(self.deployment().get('independent_approval'), True)
        self.assertEqual([entry['actor'] for entry in self.deployment()['coordinator_rules_audit']], ['orc.sh setup'])
        calls = self.rig.calls()
        rule = [i for i, line in enumerate(calls) if 'installation-rule on' in line]
        prepare = [i for i, line in enumerate(calls) if line.startswith('office_service prepare')]
        self.assertTrue(rule and prepare and prepare[0] < rule[0], calls)

    def test_r5_off_or_no_line_changes_nothing_and_never_switches_off(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        data = self.deployment()
        data['independent_approval'] = True                  # an operator switched it on
        (self.rt / 'deployment.private.json').write_text(json.dumps(data))
        for conf in ({'INDEPENDENT_APPROVAL': 'off'}, {}):
            with self.subTest(conf=conf):
                self.m.conf(**conf)
                result = self.m.run('setup')
                self.assertEqual(result.returncode, 0, text(result))
                self.assertIs(self.deployment().get('independent_approval'), True)
        self.assertFalse([line for line in self.rig.calls() if 'installation-rule on' in line])

    def test_r5_any_other_word_is_refused_as_for_own_party_rule(self):
        for word in ('yes', 'ON', '1'):
            with self.subTest(word=word):
                self.m.conf(INDEPENDENT_APPROVAL=word)
                result = self.m.run('setup')
                self.assertNotEqual(result.returncode, 0, text(result))
                self.assertIn('INDEPENDENT_APPROVAL in orc.conf must be on or off', text(result))
        self.assertEqual(self.prepares(), [])

    def test_r5_a_fresh_orc_conf_says_off_with_two_lines_of_explanation(self):
        defaults = dict(heredoc_defaults(ORC.read_text()))
        self.assertEqual(defaults.get('INDEPENDENT_APPROVAL'), 'off')
        start = ORC.read_text().index("<<EOF\n")
        lines = ORC.read_text()[start:].splitlines()
        at = lines.index('INDEPENDENT_APPROVAL=off')
        self.assertTrue(lines[at - 1].startswith('#') and lines[at - 2].startswith('#'), lines[at - 3:at + 1])
        explained = ' '.join(lines[at - 2:at])
        self.assertIn('under their own name', explained)
        self.assertIn('one person and their agents', explained)


class SetupUnderTheLockRzpl(SetupRig):
    """Round 2, point 8: setup holds BASE/orc.lock; it may run while the service runs."""

    def test_8_setup_waits_for_another_command(self):
        import fcntl
        fd = os.open(str(self.m.base / 'orc.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            setup = popen(self.m, 'setup')
            time.sleep(2)
            waited, calls = setup.poll() is None, self.rig.calls()
        finally:
            os.close(fd)
        rc, out, err = finish(setup)
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(waited, 'setup did not wait for the command that holds orc.lock')
        self.assertEqual(calls, [], 'setup worked while another command held orc.lock')

    def test_8_setup_while_the_service_runs_switches_the_rule_on(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.service_running()
        self.m.conf(INDEPENDENT_APPROVAL='on')
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIs(self.deployment().get('independent_approval'), True)
        self.assertTrue(self.m.is_running())


class ApprovalStatusRzpl(SetupRig):
    """P9: status says which approval rule is on, from what runs, not from orc.conf."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')

    def status(self):
        result = self.m.run('status')
        return text(result)

    def rule_line(self, out):
        lines = [line for line in out.splitlines() if 'approval rules:' in line]
        self.assertEqual(len(lines), 1, out)
        return lines[0]

    def test_p9_on_in_the_data_folder_and_off_in_orc_conf(self):
        data = self.deployment()
        data['independent_approval'] = True
        (self.rt / 'deployment.private.json').write_text(json.dumps(data))
        self.m.conf(INDEPENDENT_APPROVAL='off')
        out = self.status()
        self.assertIn('INDEPENDENT_APPROVAL on', self.rule_line(out))
        self.assertIn('never switches it off', out)

    def test_r3m10_the_command_that_switches_the_rule_off_is_read_back_by_a_shell(self):
        import shlex
        data = self.deployment()
        data['independent_approval'] = True
        (self.rt / 'deployment.private.json').write_text(json.dumps(data))
        base = str(self.m.base)
        line = [line for line in self.status().splitlines() if 'never switches it off' in line][0]
        command = line[line.index("'%s/install" % base) if "'%s/install" % base in line else len(line):]
        self.assertEqual(shlex.split(command),
                         [base + '/install/current/python-runtime/python/bin/python3.12',
                          base + '/install/current/kit/admin.py', '--root', base + '/runtime', 'coordinator-rules', 'off',
                          '--rule', 'independent_approval', '--actor', 'NAME'])

    def test_p9_on_in_orc_conf_and_not_yet_in_the_data_folder(self):
        self.m.conf(INDEPENDENT_APPROVAL='on')
        self.assertIn('INDEPENDENT_APPROVAL off', self.rule_line(self.status()))

    def test_p9_the_own_party_rule_from_the_settings_the_service_runs_with(self):
        (self.m.base / 'office.json').write_text('{"schema_version":1,"approval_by_another_party":true}')
        self.m.conf(OWN_PARTY_RULE='off')
        line = self.rule_line(self.status())
        self.assertIn('OWN_PARTY_RULE on', line)
        self.assertIn('INDEPENDENT_APPROVAL off', line)


class RunningRuleRzpl(SetupRig):
    """Round 3, P3: status never says that a running service has a rule that it was not started with."""

    RUNS_WITH = '(what the service runs with)'
    KEEPS = 'keeps the OWN_PARTY_RULE it was started with until it is started again'

    def setUp(self):
        super().setUp()
        self.own('off')
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')
        self.addCleanup(lambda: self.rig.top.is_dir() and self.m.run('stop'))

    def tearDown(self):
        self.m.run('stop')
        super().tearDown()

    def own(self, word):
        self.m.conf(SINGLE_MACHINE='yes')
        conf = self.m.here / 'orc.conf'
        conf.write_text(conf.read_text().replace('OWN_PARTY_RULE=off', 'OWN_PARTY_RULE=' + word))

    def said(self):
        """What status says of the approval rules, on one line."""
        lines = text(self.m.run('status')).splitlines()
        at = [i for i, line in enumerate(lines) if 'approval rules:' in line]
        self.assertEqual(len(at), 1, lines)
        return ' '.join(lines[at[0]:at[0] + 2])

    def start(self):
        self.next_second()                                      # else status cannot tell which came first
        started = self.m.run('start')
        self.assertEqual(started.returncode, 0, text(started))
        self.next_second()

    @staticmethod
    def next_second():
        time.sleep(1.05 - time.time() % 1)

    def changed_while_it_runs(self):
        self.start()
        self.assertIn('OWN_PARTY_RULE off', self.said())
        self.assertIn(self.RUNS_WITH, self.said())
        again = self.m.run('setup')                             # the same settings: nothing was changed
        self.assertEqual(again.returncode, 0, text(again))
        self.assertIn(self.RUNS_WITH, self.said())
        self.own('on')
        again = self.m.run('setup')
        self.assertEqual(again.returncode, 0, text(again))
        said = self.said()
        self.assertNotIn(self.RUNS_WITH, said)
        self.assertIn('OWN_PARTY_RULE on in the settings file', said)
        self.assertIn('was changed after the service was started', said)
        self.assertIn(self.KEEPS, said)
        self.assertEqual(self.m.run('stop').returncode, 0)
        self.assertIn('the service is not running', self.said())
        self.start()
        said = self.said()
        self.assertIn('OWN_PARTY_RULE on', said)
        self.assertIn(self.RUNS_WITH, said)
        self.assertNotIn(self.KEEPS, said)

    def test_r3p3_settings_changed_while_a_background_service_runs(self):
        self.changed_while_it_runs()

    def test_r3p3_settings_changed_while_systemd_runs_the_service(self):
        on = self.m.run('service', 'on')
        self.assertEqual(on.returncode, 0, text(on))
        self.changed_while_it_runs()

    def test_r3p3_a_start_that_cannot_be_told_is_said(self):
        self.m.service_running()                                # systemd says active, and names no process
        said = self.said()
        self.assertNotIn(self.RUNS_WITH, said)
        self.assertIn('it cannot be told when the service was started', said)
        self.assertIn(self.KEEPS, said)

    def test_r3a3_5_settings_that_cannot_be_read_are_named_as_that(self):
        cfg = self.m.base / 'office.json'
        self.start()
        cfg.unlink()
        said = self.said()
        self.assertIn('OWN_PARTY_RULE unknown', said)
        self.assertIn('the settings file %s is missing: a running service %s' % (cfg, self.KEEPS), said)
        self.assertNotIn('was changed after', said)             # nobody knows when
        for damage in ('{"approval_by', '[]', '\xff'):
            with self.subTest(damage=damage):
                cfg.write_bytes(damage.encode('latin-1'))
                said = self.said()
                self.assertIn('OWN_PARTY_RULE unknown', said)
                self.assertIn('the settings file %s is damaged (it is no JSON object), and the settings file was changed '
                              'after the service was started: a running service %s' % (cfg, self.KEEPS), said)
        if not root_here():
            cfg.write_text('{}')
            cfg.chmod(0)
            self.assertIn('the settings file %s cannot be read, and the settings file was changed after' % cfg, self.said())
            cfg.chmod(0o600)
        cfg.unlink()
        self.assertEqual(self.m.run('stop').returncode, 0)
        said = self.said()
        self.assertIn('the service is not running', said)
        self.assertIn('the settings file %s is missing' % cfg, said)

    def test_r3a4_1_settings_that_cannot_be_looked_at_cannot_be_read(self):
        cfg = self.m.base / 'office.json'
        self.start()
        cfg.unlink()
        cfg.symlink_to(cfg.name)                                # a link that names itself
        cannot = 'the settings file %s cannot be read' % cfg
        said = self.said()
        self.assertIn('OWN_PARTY_RULE unknown', said)
        self.assertIn('%s: a running service %s' % (cannot, self.KEEPS), said)
        cfg.unlink()                                            # stop reads it too
        cfg.write_text('{}')
        self.assertEqual(self.m.run('stop').returncode, 0)
        cfg.unlink()
        cfg.symlink_to(cfg.name)
        said = self.said()
        self.assertIn('OWN_PARTY_RULE unknown', said)
        self.assertIn('(the service is not running): ' + cannot, said)

    def damaged_when_stopped(self, data):
        cfg = self.m.base / 'office.json'
        cfg.write_bytes(data)
        said = self.said()
        self.assertIn('OWN_PARTY_RULE unknown', said)
        self.assertIn('(the service is not running): the settings file %s is damaged (it is no JSON object)' % cfg, said)

    def test_r3a4_2_settings_that_are_not_plain_utf_8_are_damaged_as_for_the_service(self):
        for code in ('utf-16', 'utf-16-le', 'utf-8-sig'):
            with self.subTest(encoding=code):
                self.damaged_when_stopped('{"approval_by_another_party": true}'.encode(code))

    def test_r3a4_9_settings_nested_too_deeply_are_damaged(self):
        self.damaged_when_stopped(b'[' * 200000)

    def started_and_changed(self, wait):
        """The office service, started here, and the settings changed ``wait`` seconds later, by the clock; what status
        says."""
        base, kit = self.m.base, self.m.base / 'install' / 'current' / 'kit'
        for _ in range(10):
            self.next_second()
            child = subprocess.Popen([sys.executable, str(kit / 'office_service.py'), 'run', '--root', str(self.rt), '--logs',
                                      str(base / 'logs'), '--config', str(base / 'office.json'), '--port', '7443',
                                      '--stop-seconds', '5'], env=self.m.env(), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                began = int(time.time())
                time.sleep(wait)
                (base / 'office.json').chmod(0o600)              # the time of its last change is now
                if int((base / 'office.json').stat().st_ctime) != began + wait:
                    continue
                (base / 'service.pid').write_text('%d\n' % child.pid)
                return self.said()
            finally:
                child.kill()
                child.wait()
        self.fail('no start and change within one second')

    def test_r3a3_5_within_one_second_it_cannot_be_told_which_came_first(self):
        said = self.started_and_changed(0)
        self.assertNotIn('was changed after', said)
        self.assertNotIn(self.RUNS_WITH, said)
        self.assertIn('it cannot be told when the service was started, before or after the last change of the settings file', said)
        self.assertIn(self.KEEPS, said)
        self.assertIn('the settings file was changed after the service was started', self.started_and_changed(1))

    def test_r3a3_14_a_process_that_is_not_the_service_says_nothing_about_it(self):
        self.m.service_running()
        self.next_second()                                      # later than the settings: it would pass for a service
        other = subprocess.Popen(['sleep', '60'])
        try:
            (self.m.home / '.fake-systemd-mainpid').write_text('%d\n' % other.pid)
            said = self.said()
        finally:
            other.kill()
            other.wait()
        self.assertNotIn(self.RUNS_WITH, said)
        self.assertIn('it cannot be told when the service was started', said)


class BdAtSetupRzpl(SetupRig):
    """Round 3, P2: the bd that setup starts has an end too, and holds no lock when it leaves a child behind."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.m.run('setup').returncode, 0)

    def setup_with(self, bd):
        write_exec(self.rt / 'bin' / 'bd', bd)
        return self.m.run('setup')

    def test_r3p2_a_bd_that_does_not_answer_ends_setup(self):
        script = self.m.here / 'orc.sh'
        script.write_text(script.read_text().replace('BD_SECONDS=60', 'BD_SECONDS=1'))
        result = self.setup_with('#!/bin/sh\nexec sleep 6\n')
        self.assertEqual(result.returncode, 1, text(result))
        self.assertIn('run  sh orc.sh setup  again when the machine is less busy', text(result))
        self.assertNotIn('nothing was replaced', text(result))        # prepare may have replaced it just before
        self.assertEqual(text(result).count('bd did not answer'), 1)
        self.assertNotIn('SETUP DONE', text(result))

    def test_r3p2_the_limit_is_60_seconds(self):
        self.assertEqual(ORC.read_text().count('\nBD_SECONDS=60\n'), 1)

    def test_r3p2_a_signal_from_outside_is_no_answer_and_a_loader_that_fails_is_cannot_start(self):
        for body, words in (('kill -TERM $$', 'bd did not answer'), ('kill -KILL $$', 'bd did not answer'),
                            ('exit 127', 'does not start on this machine'), ('exit 1', 'does not start on this machine'),
                            ('ulimit -c 0; kill -ILL $$', 'does not start on this machine')):
            with self.subTest(bd=body):
                result = self.setup_with('#!/bin/sh\n%s\nsleep 5\n' % body)
                self.assertEqual(result.returncode, 1, text(result))
                self.assertIn(words, text(result))

    def test_r3a3_6_only_the_limit_and_a_signal_are_no_answer(self):
        for codes, words in (((124, 125, 129, 130, 131, 133, 137, 138, 143, 152, 158, 160, 189, 190, 192), 'bd did not answer'),
                             ((2, 126, 128, 193, 199, 200, 255), 'does not start on this machine')):
            for code in codes:
                with self.subTest(exit_code=code):
                    result = self.setup_with('#!/bin/sh\nexit %d\n' % code)
                    self.assertEqual(result.returncode, 1, text(result))
                    self.assertIn(words, text(result))

    def test_r3a3_14_every_signal_of_a_program_that_cannot_run_here_is_cannot_start(self):
        for name in ('ILL', 'ABRT', 'BUS', 'FPE', 'SEGV', 'SYS'):
            with self.subTest(signal=name):
                result = self.setup_with('#!/bin/sh\nulimit -c 0\nkill -%s $$\nsleep 5\n' % name)
                self.assertEqual(result.returncode, 1, text(result))
                self.assertIn('does not start on this machine', text(result))

    def test_r3m9_a_child_that_bd_leaves_behind_does_not_hold_the_lock(self):
        import fcntl
        left = self.rig.fake / 'left-behind'
        result = self.setup_with('#!/bin/sh\nsleep 30 > /dev/null 2>&1 &\necho $! > %s\nexit 0\n' % left)
        self.addCleanup(lambda: os.kill(self.child, signal.SIGKILL))
        self.child = int(left.read_text())
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(alive(self.child), 'the child had ended already')
        fd = os.open(str(self.m.base / 'orc.lock'), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            free = True
        except BlockingIOError:
            free = False
        finally:
            os.close(fd)
        self.assertTrue(free, 'a child of bd holds orc.lock')

    def test_r3p9_setup_takes_the_lock_once_and_before_it_makes_anything(self):
        whole = ORC.read_text()
        setup = [line.strip() for line in whole[whole.index('\nsetup)\n'):whole.index('\nuser)\n')].splitlines()]
        self.assertEqual(setup.count('lock_take'), 1)
        self.assertLess(setup.index('lock_take'), [i for i, line in enumerate(setup) if line.startswith('mkdir')][0])

    def test_r3p9_a_base_that_is_a_link_is_refused_and_nothing_is_made_behind_it(self):
        outside = self.rig.top / 'outside'
        outside.mkdir()
        (self.m.home / 'linked').symlink_to(outside)
        self.m.conf()
        conf = self.m.here / 'orc.conf'
        conf.write_text(conf.read_text().replace('BASE=%s' % self.m.base, 'BASE=%s' % (self.m.home / 'linked')))
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 1, text(result))
        self.assertIn('is a symbolic link: refused', text(result))
        self.assertEqual(os.listdir(str(outside)), [])


class SlowAtVerifyRzpl(SetupRig):
    """Round 3, addition: the first bd that setup starts is the one in verify, with the real office_release.py."""

    def test_r3a2_a_bd_that_hangs_in_verify_did_not_answer(self):
        # The real tool; only its 60 seconds are 1 here.
        write_exec(self.m.here / 'office_release.py',
                   'import runpy, subprocess, sys\nreal = subprocess.run\n'
                   'def run(*args, **more):\n'
                   '    if more.get("timeout") == 60: more["timeout"] = 1\n'
                   '    return real(*args, **more)\n'
                   'subprocess.run = run\nsys.path.insert(0, %r)\n'
                   'runpy.run_path(%r, run_name="__main__")\n'
                   % (str(KIT / 'tools'), str(KIT / 'tools' / 'office_release.py')))
        install = self.m.base / 'install'
        release = install / 'releases' / 'fixture'
        release.parent.mkdir()
        (install / 'current').rename(release)
        (install / 'current').symlink_to('releases/fixture')
        (release / 'manifest.json').write_text(json.dumps(
            {'build_id': 'fixture', 'python_executable': 'python/bin/python3.12'}))
        for name in ('admin.py', 'office_service.py', 'http_service.py'):
            (release / 'kit' / name).write_text('pass\n')
        pins = {}
        (release / 'kit' / 'vendor').mkdir()
        for name, body in (('bd', b'#!/bin/sh\nexec sleep 6\n'), ('dolt', b'#!/bin/sh\nexit 0\n')):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w:gz') as archive:
                item = tarfile.TarInfo(name)
                item.size, item.mode = len(body), 0o755
                archive.addfile(item, io.BytesIO(body))
            (release / 'kit' / 'vendor' / (name + '.tar.gz')).write_bytes(data.getvalue())
            pins[name] = {'sha256': hashlib.sha256(data.getvalue()).hexdigest(), 'member': name}
        (release / 'kit' / 'versions.json').write_text(json.dumps(pins))
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 1, text(result))
        self.assertIn('bd did not answer (no answer within', text(result))
        self.assertIn('run it again when the machine is less busy', text(result))
        self.assertNotIn('cannot start', text(result))
        lines = result.stderr.decode().splitlines()             # the program has said why, and setup adds nothing
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith('office-release: bd did not answer'), lines)
        self.assertEqual(self.prepares(), [])


class AfterTheSwitchRig(SetupRig):
    """Two releases, the real office_release.py, and a bd that does not answer at one of its starts; no tests of its
    own."""

    BASE = 'orchestra office'          # with a space: the lines quote their paths
    BD = ('#!/bin/sh\necho x >> "$FAKE_DIR/bd-starts"\n'
          'if [ "$(wc -l < "$FAKE_DIR/bd-starts")" -eq "$(cat "$FAKE_DIR/bd-slow")" ]; then kill -TERM $$; sleep 3; fi\n'
          'echo bd 1\n')

    def setUp(self):
        super().setUp()
        plain, self.m.base = self.m.base, self.m.home / self.BASE
        if self.m.base != plain:
            plain.rename(self.m.base)
        self.rt, self.install = self.m.base / 'runtime', self.m.base / 'install'
        self.m.conf(SINGLE_MACHINE='yes')
        conf = self.m.here / 'orc.conf'
        conf.write_text(conf.read_text().replace('BASE=%s' % self.m.base, "BASE='%s'" % self.m.base))
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')
        real_tool(self.m)

    def tearDown(self):
        self.m.run('stop')
        super().tearDown()

    @staticmethod
    def packed(folder, mode):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode=mode) as archive:
            for path in sorted(folder.rglob('*')):
                archive.add(str(path), arcname=str(path.relative_to(folder)), recursive=False)
        return data.getvalue()

    def two_releases(self, installed):
        """The releases old and new. ``installed``: new is the current one and old the previous; else old is the current
        one and new is the release file beside orc.sh."""
        releases = self.install / 'releases'
        releases.mkdir()
        (self.install / 'current').rename(releases / 'old')
        old, new = releases / 'old', (releases if installed else self.rig.top) / 'new'
        kit, pins = old / 'kit', {}
        # The service is imported by the check of the release, and run by orc.sh.
        for name in ('admin.py', 'office_service.py'):
            whole = (kit / name).read_text()
            (kit / name).write_text('if __name__ == "__main__":\n    exec(compile(%r, __file__, "exec"))\n' % whole)
        # With a number in python-ended, the import of that turn is ended by TERM, once.
        (kit / 'http_service.py').write_text(
            'import os, signal, time\nturns = os.path.join(os.environ["FAKE_DIR"], "python-ended")\n'
            'if os.path.exists(turns):\n    left = int(open(turns).read()) - 1\n    os.unlink(turns)\n'
            '    if left:\n        open(turns, "w").write(str(left))\n'
            '    else:\n        os.kill(os.getpid(), signal.SIGTERM)\n        time.sleep(3)\n')
        (kit / 'vendor').mkdir()
        for name, body in (('bd', self.BD), ('dolt', '#!/bin/sh\nexit 0\n')):
            folder = self.rig.top / ('program-' + name)
            folder.mkdir()
            write_exec(folder / name, body)
            data = self.packed(folder, 'w:gz')
            (kit / 'vendor' / (name + '.tar.gz')).write_bytes(data)
            pins[name] = {'sha256': hashlib.sha256(data).hexdigest(), 'member': name}
        (kit / 'versions.json').write_text(json.dumps(pins))
        shutil.copytree(str(old), str(new), symlinks=True)
        for release in (old, new):
            parts = {'source.tar': self.packed(release / 'kit', 'w'),
                     'python.tar.gz': self.packed(release / 'python-runtime', 'w:gz')}
            parts['manifest.json'] = json.dumps(
                {'schema_version': 1, 'build_id': release.name, 'python_executable': 'python/bin/python3.12',
                 'source_sha256': hashlib.sha256(parts['source.tar']).hexdigest(),
                 'python_sha256': hashlib.sha256(parts['python.tar.gz']).hexdigest()}).encode()
            (release / 'manifest.json').write_bytes(parts['manifest.json'])
        package = self.m.here / 'orchestra-office-20261226.tar.gz'              # the last one packed: new
        with tarfile.open(str(package), mode='w:gz') as archive:
            for name, data in parts.items():
                item = tarfile.TarInfo(name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        package.with_name(package.name + '.sha256').write_text(hashlib.sha256(package.read_bytes()).hexdigest() + '\n')
        (self.install / 'current').symlink_to('releases/new' if installed else 'releases/old')
        if installed:
            (self.install / 'previous').symlink_to('releases/old')

    def links(self):
        return [os.readlink(str(self.install / name)) for name in ('current', 'previous')]

    def slow_at(self, start):
        """bd is ended by TERM at that start, counted from now, and answers at every other one."""
        (self.rig.fake / 'bd-slow').write_text('%d\n' % start)
        (self.rig.fake / 'bd-starts').write_text('')

    def person(self, word):
        """Types  sh orc.sh WORD  and then only what the last line says: for a program that did not answer, when a line
        before it says so in these words, and else what comes after "otherwise". Where it names no command, the same
        again, as the line of the tool says. (The first result, every command typed.)"""
        first = last = self.m.run(word)
        typed = []
        while last.returncode != 0 and len(typed) < 6:
            *before, line = text(last).splitlines()
            line = line.split('therwise')[0 if 'did not answer' in ' '.join(before) else -1]
            says = [command for no, command in re.findall(r'(not )?(?:run|again with)  (\S.*?\S)(?=  [a-z]|$)', line)
                    if not no] or ['sh orc.sh ' + word]
            for command in says:
                typed.append(command)
                last = self.m.typed(command)
                if last.returncode != 0:
                    break
        self.assertEqual(last.returncode, 0, text(last))
        return first, typed

    def slow_verify(self, result):
        self.assertEqual(result.returncode, 1, text(result))
        self.assertIn('bd did not answer (signal 15 ended it before it answered)', text(result))
        line = text(result).splitlines()[-1]
        self.assertTrue(line.startswith('orc: STOPPED: verify failed'), text(result))
        self.assertNotRegex(line, r'sh orc\.sh [a-z]+\.|install.?\.(?: |$)')      # no full stop behind a command
        return line

    def verify_command(self):
        python = next(p for p in ('/usr/libexec/platform-python', '/usr/bin/python3') if os.access(p, os.X_OK))
        return "'%s' '%s' verify --install-root '%s'" % (python, self.m.here / 'office_release.py', self.install)


class SlowAfterTheSwitchRzpl(AfterTheSwitchRig):
    """Round 3, addition 2: bd does not answer in the verify of back and upgrade, after the links have changed. A person
    who does only what the lines say ends on the release they asked for."""

    def test_r3a2_1_after_back_the_last_line_leads_to_the_older_release(self):
        self.two_releases(installed=True)
        self.slow_at(2)
        first, typed = self.person('back')
        self.assertEqual(self.links(), ['releases/old', 'releases/new'], typed)
        line = self.slow_verify(first)
        self.assertIn('the release before is the current one already, so do not run  sh orc.sh back  again', line)
        self.assertEqual(typed, [self.verify_command(), 'sh orc.sh start'])
        self.assertTrue(line.endswith('  sh orc.sh start'), line)
        self.assertIn('office_service run', '\n'.join(self.rig.calls()))

    def test_r3a2_1_when_the_check_is_slow_again_the_same_lines_hold(self):
        self.two_releases(installed=True)
        self.slow_at(2)
        self.slow_verify(self.m.run('back'))
        self.slow_at(1)
        again = self.m.typed(self.verify_command())
        self.assertEqual(again.returncode, 1, text(again))
        self.assertIn('run it again when the machine is less busy', text(again))
        self.assertEqual(self.m.typed(self.verify_command()).returncode, 0)
        self.assertEqual(self.links(), ['releases/old', 'releases/new'])

    def test_r3a2_1_a_slow_bd_before_the_switch_is_a_second_back(self):
        self.two_releases(installed=True)
        self.slow_at(1)
        first = self.m.run('back')
        self.assertEqual(self.links(), ['releases/new', 'releases/old'])
        self.assertIn('Nothing was changed: bd did not answer', text(first))
        self.assertTrue(text(first).endswith('orc: STOPPED: could not go back\n'), text(first))
        self.assertEqual(self.m.run('back').returncode, 0)
        self.assertEqual(self.links(), ['releases/old', 'releases/new'])

    def test_r3a2_2_after_upgrade_the_last_line_leads_to_the_newer_release(self):
        self.two_releases(installed=False)
        self.slow_at(2)
        first, typed = self.person('upgrade')
        self.assertEqual(self.links(), ['releases/new', 'releases/old'], typed)
        line = self.slow_verify(first)
        self.assertEqual(typed, ['sh orc.sh upgrade'])
        self.assertTrue(line.endswith('therwise run  sh orc.sh back'), line)

    def no_scratch_folder_at(self, turn):
        """The scratch folder of that trial cannot be made: once, and counted over every start of the tool."""
        (self.rig.fake / 'scratch-full').write_text(str(turn))
        real_tool(self.m, 'import os, tempfile\nreal, turns = tempfile.mkdtemp, os.path.join(os.environ["FAKE_DIR"], "scratch-full")\n'
                          'def mkdtemp(*args, **more):\n'
                          '    if more.get("prefix") == "office-release-verify-" and os.path.exists(turns):\n'
                          '        left = int(open(turns).read()) - 1\n        os.unlink(turns)\n'
                          '        if not left: raise OSError(28, "No space left on device")\n'
                          '        open(turns, "w").write(str(left))\n'
                          '    return real(*args, **more)\n'
                          'tempfile.mkdtemp = mkdtemp\n')

    def test_r3a3_3_a_python_that_a_signal_ends_after_upgrade_leads_to_the_newer_release(self):
        self.two_releases(installed=False)
        self.slow_at(0)
        (self.rig.fake / 'python-ended').write_text('1')
        first, typed = self.person('upgrade')
        self.assertEqual((typed, self.links()), (['sh orc.sh upgrade'], ['releases/new', 'releases/old']), text(first))
        self.assertEqual(first.returncode, 1)
        self.assertIn('office-release: The current release, new: its own Python did not answer (signal 15 ended it before it '
                      'answered): run it again when the machine is less busy\n', text(first))
        self.assertNotIn('cannot be used', text(first))

    def test_r3a4_5_a_python_whose_name_is_too_long_leads_to_back(self):
        self.two_releases(installed=True)
        self.slow_at(0)
        path = self.install / 'releases' / 'new' / 'manifest.json'
        path.write_text(json.dumps(dict(json.loads(path.read_text()), python_executable='python/bin/' + 'p' * 300)))
        package = self.m.here / 'orchestra-office-20261226.tar.gz'               # the same release, with that manifest
        with tarfile.open(str(package)) as archive:
            parts = {item.name: archive.extractfile(item).read() for item in archive}
        parts['manifest.json'] = path.read_bytes()
        with tarfile.open(str(package), mode='w:gz') as archive:
            for name, data in parts.items():
                item = tarfile.TarInfo(name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        package.with_name(package.name + '.sha256').write_text(hashlib.sha256(package.read_bytes()).hexdigest() + '\n')
        first, typed = self.person('upgrade')
        self.assertEqual((typed, self.links()), (['sh orc.sh back'], ['releases/old', 'releases/new']), text(first))
        self.assertIn('office-release: The current release, new, cannot be used: ', text(first))
        self.assertNotIn('did not answer (', text(first))

    def test_r3a3_3_a_python_that_a_signal_ends_after_back_leads_to_the_older_release(self):
        self.two_releases(installed=True)
        self.slow_at(0)
        (self.rig.fake / 'python-ended').write_text('2')         # 1: before the switch, 2: after it
        first, typed = self.person('back')
        self.assertEqual((typed, self.links()), ([self.verify_command(), 'sh orc.sh start'], ['releases/old', 'releases/new']))
        self.assertIn('The current release, old: its own Python did not answer', text(first))
        self.assertNotIn('cannot be used', text(first))

    def test_r3a3_8_without_room_for_the_check_the_same_command_again_is_enough(self):
        self.two_releases(installed=False)
        self.slow_at(0)
        why = ('it could not be tried, so its programs did not answer (no scratch folder can be made: No space left on device): '
               'run it again when the machine has room for it\n')
        for turn in (1, 2):                                     # verify: for Python, and for bd and dolt
            with self.subTest(command='upgrade', turn=turn):
                (self.install / 'current').unlink()
                (self.install / 'current').symlink_to('releases/old')
                if os.path.lexists(str(self.install / 'previous')):
                    (self.install / 'previous').unlink()
                self.no_scratch_folder_at(turn)
                first, typed = self.person('upgrade')
                self.assertEqual((typed, self.links()), (['sh orc.sh upgrade'], ['releases/new', 'releases/old']), text(first))
                self.assertIn(why, text(first))
        for name, to in (('current', 'releases/new'), ('previous', 'releases/old')):
            (self.install / name).unlink()
            (self.install / name).symlink_to(to)
        self.no_scratch_folder_at(1)
        first, typed = self.person('back')
        self.assertEqual((typed, self.links()), (['sh orc.sh back'], ['releases/old', 'releases/new']), text(first))
        self.assertIn('office-release: Nothing was changed: ' + why, text(first))
        self.assertNotIn('cannot be used', text(first))
        self.assertNotIn('activate', text(first))


class UnitAfterASlowBackRzpl(AfterTheSwitchRig):
    """Round 3, addition 2: back ends before it looks at the unit; start does that before it starts anything."""

    BASE = 'orchestra-office'          # the fake systemctl cuts a path at a space

    def test_r3a2_1_start_puts_the_unit_right_as_back_would_have_done(self):
        self.two_releases(installed=True)
        on = self.m.run('service', 'on')
        self.assertEqual(on.returncode, 0, text(on))
        unit = self.m.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        whole = unit.read_text()
        gate = [line for line in whole.splitlines(True) if line.startswith('ExecStartPre=')]
        self.assertEqual(len(gate), 1, whole)
        unit.write_text(whole.replace(gate[0], ''))                              # as an older orc.sh wrote it
        self.slow_at(2)
        first, typed = self.person('back')
        self.slow_verify(first)
        self.assertEqual(typed[-1], 'sh orc.sh start')
        self.assertEqual(unit.read_text(), whole)
        self.assertEqual(self.links(), ['releases/old', 'releases/new'])


class SettingsFileRzpl(SetupRig):
    """Round 3, addition: the settings are written into BASE only, and only as a file."""

    def setUp(self):
        super().setUp()
        self.cfg, self.new = self.m.base / 'office.json', self.m.base / 'office.json.new'
        self.outside = self.rig.top / 'outside'

    def test_r3a6_nothing_is_written_through_a_link_at_the_temporary_name(self):
        self.outside.write_text('of somebody else')
        self.outside.chmod(0o644)
        for target in (self.outside, self.rig.top / 'nowhere'):
            with self.subTest(target=target.name):
                self.new.symlink_to(target)
                result = self.m.run('setup')
                self.assertEqual(result.returncode, 0, text(result))
                self.assertEqual((self.outside.read_text(), self.outside.stat().st_mode & 0o777),
                                 ('of somebody else', 0o644))
                self.assertFalse((self.rig.top / 'nowhere').exists())
                self.assertFalse(self.cfg.is_symlink())
                self.assertEqual(json.loads(self.cfg.read_text())['schema_version'], 1)
                self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
                self.assertFalse(os.path.lexists(str(self.new)))

    def test_r3a6_a_folder_in_the_place_of_the_settings_ends_setup(self):
        for what in ('folder', 'link'):
            with self.subTest(what=what):
                self.cfg.rename(self.rig.top / ('before-' + what))
                if what == 'folder':
                    self.cfg.mkdir()
                else:
                    self.outside.mkdir()
                    self.cfg.symlink_to(self.outside)
                result = self.m.run('setup')
                self.assertEqual(result.returncode, 1, text(result))
                self.assertNotIn('SETUP DONE', text(result))
                self.assertEqual(len([line for line in text(result).splitlines()
                                      if 'office.json is a folder, or a link to one' in line]), 1, text(result))
                self.assertEqual(os.listdir(str(self.cfg)), [])
                self.assertFalse(os.path.lexists(str(self.new)))

    def test_r3a6_a_folder_at_the_temporary_name_ends_setup_and_stays(self):
        self.new.mkdir()
        (self.new / 'kept').write_text('')
        before = self.cfg.read_text()
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 1, text(result))
        self.assertEqual(len(result.stderr.decode().splitlines()), 1, text(result))
        self.assertIn('office.json.new cannot be removed', text(result))
        self.assertEqual((self.cfg.read_text(), os.listdir(str(self.new))), (before, ['kept']))

    def ended(self, word):
        """orc.sh WORD, or None when it still waits after 30 seconds."""
        process = popen(self.m, word)
        try:
            out, err = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            return None
        return subprocess.CompletedProcess([], process.returncode, out, err)

    def test_r3a3_1_a_pipe_or_a_socket_in_the_place_of_the_settings_is_refused_and_nothing_waits(self):
        import socket
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')
        self.m.conf(SINGLE_MACHINE='yes')
        self.cfg.unlink()
        for what in ('pipe', 'socket'):
            if what == 'pipe':
                os.mkfifo(str(self.cfg), 0o600)
            else:
                self.cfg.unlink()
                with socket.socket(socket.AF_UNIX) as made:
                    here = os.getcwd()
                    os.chdir(str(self.cfg.parent))              # a socket's path is short
                    try:
                        made.bind(self.cfg.name)
                    finally:
                        os.chdir(here)
            mode = self.cfg.lstat().st_mode
            for word in ('setup', 'start'):
                with self.subTest(what=what, command=word):
                    result = self.ended(word)
                    self.assertIsNotNone(result, '%s waits for the %s' % (word, what))
                    self.assertEqual(result.returncode, 1, text(result))
                    self.assertEqual(result.stderr.decode().splitlines(), [
                        'orc: STOPPED: %s is no regular file (a pipe, a socket or a device), and the settings file belongs '
                        'there: refused. Remove it by hand and run this again' % self.cfg])
                    self.assertEqual(self.cfg.lstat().st_mode, mode)
                    self.assertFalse(os.path.lexists(str(self.new)))
            with self.subTest(what=what, command='status'):
                result = self.ended('status')
                self.assertIsNotNone(result, 'status waits for the %s' % what)
                self.assertIn('approval rules: OWN_PARTY_RULE unknown', text(result))
                self.assertIn('the settings file %s is no regular file' % self.cfg, text(result))

    def test_r3a3_1_a_link_to_a_pipe_is_replaced(self):
        os.mkfifo(str(self.outside))
        self.cfg.unlink()
        self.cfg.symlink_to(self.outside)
        result = self.ended('setup')
        self.assertIsNotNone(result, 'setup waits for the pipe')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse(self.cfg.is_symlink())
        self.assertEqual(json.loads(self.cfg.read_text())['schema_version'], 1)
        self.assertTrue(self.outside.is_fifo())

    def test_r3a4_6_a_link_that_names_itself_is_replaced(self):
        self.cfg.unlink()
        self.cfg.symlink_to(self.cfg.name)
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertFalse(self.cfg.is_symlink())
        self.assertEqual(json.loads(self.cfg.read_text())['schema_version'], 1)
        self.assertFalse(os.path.lexists(str(self.new)))

    def test_r3a4_6_settings_that_cannot_be_put_in_their_place_leave_no_temporary_file(self):
        self.cfg.write_text('{"old": true}')
        for name in ('mv', 'chmod'):
            with self.subTest(fails=name):
                write_exec(self.rig.bin / name, '#!/bin/sh\nfor f; do case "$f" in *office.json.new) exit 1 ;; esac; done\n'
                                                'exec /bin/%s "$@"\n' % name)
                result = self.m.run('setup')
                (self.rig.bin / name).unlink()
                self.assertEqual(result.returncode, 1, text(result))
                self.assertEqual(text(result).splitlines()[-1], 'orc: STOPPED: could not write %s' % self.cfg)
                self.assertFalse(os.path.lexists(str(self.new)), 'office.json.new stays')
                self.assertEqual(self.cfg.read_text(), '{"old": true}')

    @unittest.skipIf(root_here(), 'mv does not ask root')
    def test_r3a3_1_settings_of_mode_400_are_replaced_at_a_terminal_without_a_question(self):
        import pty
        self.cfg.write_text('{"old": true}')
        self.cfg.chmod(0o400)
        ours, theirs = pty.openpty()
        try:
            os.write(ours, b'\n' * 5)                           # Enter, whatever is asked
            process = popen(self.m, 'setup', stdin=theirs)
            out, err = process.communicate(timeout=60)
        finally:
            os.close(ours)
            os.close(theirs)
        said = (out + err).decode()
        self.assertEqual(process.returncode, 0, said)
        self.assertIn('SETUP DONE', said)
        self.assertEqual(json.loads(self.cfg.read_text()).get('schema_version'), 1, 'SETUP DONE with the old settings')
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        self.assertFalse(os.path.lexists(str(self.new)))

    def test_r3a3_10_a_temporary_file_that_stays_is_named(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        before = self.cfg.read_text()
        write_exec(self.rig.bin / 'rm', '#!/bin/sh\nfor f; do case "$f" in *office.json.new) [ -s "$f" ] && exit 1 ;; esac; '
                                        'done\nexec /bin/rm "$@"\n')
        result = self.m.run('setup')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertTrue(self.new.exists())
        self.assertEqual(self.cfg.read_text(), before)
        self.assertEqual(len([line for line in text(result).splitlines()
                              if '%s cannot be removed' % self.new in line]), 1, text(result))

    def test_r3a3_14_a_link_to_the_same_settings_is_replaced(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.cfg.rename(self.outside)
        self.cfg.symlink_to(self.outside)
        whole = self.outside.read_text()
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.assertFalse(self.cfg.is_symlink())
        self.assertEqual((self.cfg.read_text(), self.outside.read_text()), (whole, whole))

    def test_r3a3_14_the_same_settings_with_other_rights_get_600(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.cfg.chmod(0o644)
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)

    def test_r3a2_4_start_refuses_a_folder_in_the_place_of_the_settings(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')
        self.m.conf(SINGLE_MACHINE='yes')
        for what in ('folder', 'link'):
            with self.subTest(what=what):
                if os.path.lexists(str(self.cfg)):
                    self.cfg.rename(self.rig.top / ('before-' + what))
                if what == 'folder':
                    self.cfg.mkdir()
                else:
                    self.outside.mkdir()
                    self.cfg.symlink_to(self.outside)
                result = self.m.run('start')
                self.assertEqual(result.returncode, 1, text(result))
                self.assertIn('office.json is a folder, or a link to one', text(result).splitlines()[-1])
                self.assertEqual(os.listdir(str(self.cfg)), [])
                self.assertFalse([line for line in self.rig.calls() if line.startswith('office_service run')])


class ApprovalAtStartRzpl(SetupRig):
    """P7: start switches the rule on before the service answers its first request."""

    def test_8_start_refuses_another_word_before_it_writes_anything(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')
        self.m.conf(INDEPENDENT_APPROVAL='maybe', SINGLE_MACHINE='yes')
        (self.m.base / 'orc.lock').unlink(missing_ok=True)
        before = snapshot(self.m.base)
        result = self.m.run('start', '--spare-is-stopped', 'fixture')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('INDEPENDENT_APPROVAL in orc.conf must be on or off', text(result))
        self.assertEqual(snapshot(self.m.base), before)

    def test_p7_start_switches_it_on_before_the_service_starts(self):
        self.assertEqual(self.m.run('setup').returncode, 0)
        self.m.role('primary 1 2026-12-22T00:00:00Z')
        self.m.conf(INDEPENDENT_APPROVAL='on', SINGLE_MACHINE='yes')
        result = self.m.run('start')
        self.assertEqual(result.returncode, 0, text(result))
        rules = read(self.rig.fake / 'run-rules').split()
        self.assertEqual(rules, [str(self.rt), 'on'], rules)
        self.assertEqual([e['actor'] for e in self.deployment()['coordinator_rules_audit']], ['orc.sh start'])
        self.m.run('stop')


class TakeOverRuleAndOperatorsRzpl(TakeOverBase):
    """P7 after take-over, P8 the operators of the copy."""

    def setUp(self):
        super().setUp()
        (self.rig.fake / 'backup-operators').write_text('opsone\nopstwo\n')

    def operators_here(self):
        try:
            return json.loads((self.s.base / 'runtime' / 'deployment.private.json').read_text()).get('operators')
        except (OSError, ValueError):
            return None

    def test_p7_the_rule_is_on_before_the_new_runtime_answers_anything(self):
        self.s.conf(PEER='primary', PEER_ORC=str(self.p.here / 'orc.sh'), INDEPENDENT_APPROVAL='on')
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        rt = str(self.s.base / 'runtime')
        starts = [line.split()[1] for line in read(self.rig.fake / 'run-rules').splitlines() if line.split()[0] == rt]
        self.assertGreaterEqual(len(starts), 2, starts)                 # the warm-up, then the service
        self.assertEqual(set(starts), {'on'}, 'a service of the new runtime started with the rule off: %s' % starts)
        self.assertIn('INDEPENDENT_APPROVAL: on', result.stdout.decode())

    def test_p7_with_off_here_the_report_says_what_the_copy_cannot_tell(self):
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        out = result.stdout.decode()
        self.assertIn('the copy does not record whether the former primary had it on', out)

    def test_p8_the_operators_of_the_copy_are_listed_and_named(self):
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertEqual(self.operators_here(), ['opsone', 'opstwo'])
        for line in self.restores():
            self.assertIn('--restore-operators', line)
            self.assertIn('--reason take-over from copy %s' % self.stamp, line)
        last = result.stdout.decode().strip().splitlines()[-7:]
        named = [line for line in last if 'Operators restored' in line]
        self.assertEqual(len(named), 1, last)
        self.assertIn('opsone, opstwo', named[0])

    def printed(self, action):
        """The admin.py commands with ``action`` in what take-over printed, as a shell would read them."""
        import shlex
        base = str(self.s.base)
        head = [base + '/install/current/python-runtime/python/bin/python3.12', base + '/install/current/kit/admin.py',
                '--root', base + '/runtime']
        found = []
        for line in self.out.splitlines():
            at = line.find("'%s' '%s' --root '%s' %s " % (head[0], head[1], head[3], action))
            if at >= 0:
                words = shlex.split(line[at:].split('  (')[0])
                self.assertEqual(words[:4], head)
                found.append(words[4:])
        return found

    def test_6_an_operator_removed_after_the_copy_is_named_with_the_command_that_removes_one(self):
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.out = result.stdout.decode()
        lines = [line for line in self.out.splitlines()
                 if 'an operator removed on the former primary after copy %s' % self.stamp in line]
        self.assertEqual(len(lines), 1, self.out)
        self.assertEqual(self.printed('operators remove'),
                         [['operators', 'remove', 'NAME', '--confirm-revoke', '--actor', 'OPERATOR', '--reason', 'TEXT']])
        self.assertEqual(self.printed('coordinator-rules on'),
                         [['coordinator-rules', 'on', '--rule', 'independent_approval', '--actor', 'NAME']])

    def test_r3p9_a_printed_command_is_never_given_to_echo(self):
        """dash's echo reads a backslash in a path as the beginning of a control character."""
        lines = [line for line in ORC.read_text().splitlines() if '$(admin_cmd)' in line]
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertRegex(line, r"^ *(say|printf '%s\\n') ")

    def test_6_the_command_that_adds_an_operator_is_complete(self):
        result = self.s.run('take-over', '--revoke-credentials')
        self.assertEqual(result.returncode, 0, text(result))
        self.out = result.stdout.decode()
        self.assertEqual(self.printed('operators add'),
                         [['operators', 'add', 'NAME', '--actor', 'OPERATOR', '--reason', 'TEXT']])

    def test_m6_only_exit_3_of_a_restore_is_accepted_and_only_when_operators_were_asked_for(self):
        listed = names_of_copy(self.s.base / 'copies' / self.stamp)
        self.assertGreaterEqual(len(listed), 2, listed)
        # 3: the operators were not re-granted. 4: a part of the project (files, interviews) was not restored.
        for args, code in ((['--revoke-credentials'], 3), (['--revoke-credentials'], 4), ([], 4), ([], 1)):
            for name in (listed[0], listed[-1]):                # the last one also restores the web state: a line of its own
                with self.subTest(args=args, code=code, project=name):
                    (self.rig.fake / 'restore-exit').write_text(name + '\n')
                    (self.rig.fake / 'restore-exit-code').write_text(str(code))
                    result = self.s.run('take-over', *args)
                    self.assertNotEqual(result.returncode, 0, text(result))
                    self.assertIn('the restore of %s' % name, text(result))
                    self.assert_left_as_spare()

    def test_p8_revoke_credentials_leaves_the_operators_out_and_says_so(self):
        result = self.s.run('take-over', '--revoke-credentials')
        self.assertEqual(result.returncode, 0, text(result))
        for line in self.restores():
            self.assertNotIn('--restore-operators', line)
        self.assertIn(self.operators_here(), (None, []))
        out = result.stdout.decode()
        self.assertIn('Operators: NOT restored (--revoke-credentials', out)

    def test_p8_a_re_grant_that_could_not_be_made_does_not_undo_the_take_over(self):
        (self.rig.fake / 'regrant-busy').write_text('')
        result = self.s.run('take-over')
        self.assertEqual(result.returncode, 0, text(result))
        self.assertIn('the operators were NOT re-granted', result.stdout.decode())

    def test_p1_take_over_refuses_a_runtime_whose_prepare_did_not_finish(self):
        (self.rig.fake / 'prepare-leaves-mark').write_text('')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('did not finish', text(result))
        self.assert_left_as_spare()

    def test_r5_take_over_refuses_another_word_before_it_changes_anything(self):
        self.s.conf(PEER='primary', PEER_ORC=str(self.p.here / 'orc.sh'), INDEPENDENT_APPROVAL='maybe')
        result = self.s.run('take-over')
        self.assertNotEqual(result.returncode, 0, text(result))
        self.assertIn('INDEPENDENT_APPROVAL in orc.conf must be on or off', text(result))
        self.assertEqual(self.s.role_now(), ['spare', '1'])
        self.assertEqual(tree(self.s.base / 'runtime'), self.original_runtime)

if __name__ == '__main__':
    unittest.main()
