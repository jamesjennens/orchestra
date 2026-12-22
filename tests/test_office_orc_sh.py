"""office-install/orc.sh, the office helper script (kittrial-kmzx, office Orchestra on two machines).

orc.sh is a POSIX sh script, so these tests run it under ``sh`` in a temporary folder with a fake
install tree (a fake ``admin.py``, ``office_service.py`` and ``office_verify.py`` behind a fake
``python3.12``), and with a fake ``ssh``, ``systemctl`` and ``loginctl`` first on PATH. Nothing
here touches a real service, host, key or web-state file: the "spare" is a second temporary folder
that the fake ``ssh`` runs commands in.

The script under test is office-install/orc.sh, or the file named by ORC_SH_UNDER_TEST (the mutant
runner, tests/office_orc_sh_mutants.py, points it at mutated copies).
"""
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
STAMP_RE = re.compile(r'^[0-9]{8}T[0-9]{6}Z$')

FAKE_ADMIN = r'''
import json, os, shutil, sys
from pathlib import Path
fake = Path(os.environ['FAKE_DIR'])
with open(fake / 'calls.log', 'a') as log:
    log.write('admin ' + ' '.join(sys.argv[1:]) + '\n')
args = sys.argv[1:]
root = Path(args[args.index('--root') + 1])
cmd = args[args.index('--root') + 2:]
def names(f):
    p = fake / f
    return [n for n in p.read_text().split() if n] if p.is_file() else []
projects = names('projects')
incomplete = set(names('incomplete'))
skip = set(names('skip')) | incomplete
backups = root / 'backups'
if cmd[:2] == ['backup', '--all']:
    backups.mkdir(parents=True, exist_ok=True)
    for n in projects:
        if n in incomplete:
            print('project %s: backup failed' % n, file=sys.stderr); continue
        (backups / n).mkdir(exist_ok=True)
        (backups / n / 'native.bin').write_bytes(os.urandom(64))
        (backups / (n + '.coordination.json')).write_text(json.dumps({'project': n}))
    (backups / 'http-state.json').write_text('{"schema_version":1,"fixture":true}')
    (backups / 'http-state.json.records.sqlite3').write_bytes(b'fixture records')
    record = {'schema_version': 1, 'scope': 'all',
              'status': 'incomplete' if incomplete else 'complete',
              'projects': [{'name': n, 'status': 'skipped' if n in incomplete else 'complete'} for n in projects]}
    (backups / 'backup-status.json').write_text(json.dumps(record))
    sys.exit(1 if incomplete else 0)
if cmd[:1] == ['backup-status']:
    record = json.loads((backups / 'backup-status.json').read_text())
    print(json.dumps(record))
    if '--require-complete' in cmd and incomplete:
        sys.exit('backup-status: not every project has a complete backup pair on disk: '
                 + '; '.join('%s: skipped' % n for n in sorted(incomplete)))
    sys.exit(0)
if cmd[:1] == ['backup-copy']:
    dest = Path(cmd[1]); dest.mkdir(parents=True, exist_ok=True)
    copied = []
    for n in projects:
        if n in skip:
            continue
        shutil.copytree(str(backups / n), str(dest / n))
        shutil.copy2(str(backups / (n + '.coordination.json')), str(dest / (n + '.coordination.json')))
        copied.append(n)
    for f in ('http-state.json', 'http-state.json.records.sqlite3'):
        shutil.copy2(str(backups / f), str(dest / f))
    if not skip:
        shutil.copy2(str(backups / 'backup-status.json'), str(dest / 'backup-status.json'))
    (dest / 'backup-copy-run.json').write_text(json.dumps(
        {'schema_version': 1, 'kind': 'backup-copy-run', 'status': 'partial' if skip else 'complete',
         'copied': copied, 'skipped': [{'name': n, 'reason': 'not complete'} for n in sorted(skip)]}))
    for n in sorted(skip):
        print('backup-copy skipped %s: not complete' % n, file=sys.stderr)
    sys.exit('backup-copy copied %d project(s) and skipped %d' % (len(copied), len(skip)) if skip else 0)
if cmd[:2] == ['operators', 'list']:
    print(json.dumps({'operators': names('operators')}))
    sys.exit(0)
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
    swap = fake / 'swap-scratch'
    if swap.is_file() and 'drill-scratch' in str(root):
        # The drill's scratch folder is swapped for a symbolic link while the drill runs.
        scratch = root.parent
        os.rename(str(scratch), str(scratch) + '.moved')
        os.symlink(swap.read_text().strip(), str(scratch))
        swap.unlink()
    (root / 'projects' / dst).mkdir(parents=True)
    (root / 'projects' / dst / 'restored-from').write_text(str(backups / src))
    if '--restore-http-state' in cmd:
        print('HTTP state restored; came back enabled since the copy: agent fixture-agent (fixture)')
    print('restored %s into %s' % (src, dst))
    sys.exit(0)
print('fake admin.py: unexpected command %r' % cmd, file=sys.stderr)
sys.exit(2)
'''

FAKE_SERVICE = r'''
import os, sys
from pathlib import Path
with open(Path(os.environ['FAKE_DIR']) / 'calls.log', 'a') as log:
    log.write('office_service ' + ' '.join(sys.argv[1:]) + '\n')
if sys.argv[1:2] == ['health']:
    print('version=fixture db=up web=up')
if sys.argv[1:2] == ['run']:
    import time
    time.sleep(120)
if Path(sys.argv[0]).name == 'office_verify.py':
    print('{"fixture": "verify"}')
    sys.exit(1 if (Path(os.environ['FAKE_DIR']) / 'verify-fail').is_file() else 0)
if sys.argv[1:2] == ['prepare']:
    root = Path(sys.argv[sys.argv.index('--root') + 1])
    root.mkdir(parents=True)
    (root / 'deployment.private.json').write_text('{"unit": "office-foreground", "fixture": true}')
'''

# ssh [options] HOST COMMAND: runs COMMAND with sh in FAKE_SSH_HOSTS/HOST (HOME there too), stdin passed
# through. A host with no folder is unreachable (exit 255, as ssh does).
FAKE_SSH = r'''#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    -o|-i|-p|-l|-F) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
host=$1; shift
echo "ssh $host $*" >> "$FAKE_DIR/calls.log"
dir=$FAKE_SSH_HOSTS/$host
[ -d "$dir" ] || { echo "ssh: connect to host $host port 22: No route to host" >&2; exit 255; }
cd "$dir" && HOME=$dir/home exec sh -c "$*"
'''

FAKE_SYSTEMCTL = r'''#!/bin/sh
echo "systemctl $*" >> "$FAKE_DIR/calls.log"
[ "$1" = --user ] && shift
state=$HOME/.fake-systemd-active
case "$1" in
  is-active) [ -f "$state" ] ;;
  start)
    unit=$HOME/.config/systemd/user/$2
    if [ -f "$unit" ]; then
      grep '^ExecStartPre=' "$unit" | sed 's/^ExecStartPre=//' > "$HOME/.fake-pre"
      while read -r pre; do sh -c "$pre" < /dev/null || exit 1; done < "$HOME/.fake-pre"
    fi
    [ -f "$FAKE_DIR/start-fail" ] && exit 1
    : > "$state" ;;
  stop) rm -f "$state" ;;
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
        self.dir = top / name
        self.home = self.dir / 'home'
        self.here = self.home / 'orc'
        self.base = self.home / 'orchestra-office'
        self.here.mkdir(parents=True)
        shutil.copy2(str(ORC), str(self.here / 'orc.sh'))
        kit = self.base / 'install' / 'current' / 'kit'
        write_exec(self.base / 'install' / 'current' / 'python-runtime' / 'python' / 'bin' / 'python3.12',
                   '#!/bin/sh\nexec %s "$@"\n' % sys.executable)
        write_exec(kit / 'admin.py', FAKE_ADMIN)
        write_exec(kit / 'office_service.py', FAKE_SERVICE)
        write_exec(kit / 'tools' / 'office_verify.py', FAKE_SERVICE)
        (self.base / 'runtime').mkdir(parents=True)
        (self.base / 'logs').mkdir(parents=True)
        (self.base / 'office.json').write_text('{}')

    def conf(self, **extra):
        lines = ['BASE=%s' % self.base, 'PORT=7443', 'DBPORT=13307', 'GITDIR=', 'MODE=tunnel',
                 'ADDRESS=localhost', 'OWN_PARTY_RULE=off']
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

    def run(self, *args, stdin=None):
        env = {'PATH': '%s:/usr/bin:/bin' % self.rig.bin, 'HOME': str(self.home), 'LANG': 'C',
               'FAKE_DIR': str(self.rig.fake), 'FAKE_SSH_HOSTS': str(self.rig.hosts),
               'TMPDIR': str(self.rig.tmp), 'TZ': 'America/Toronto'}
        return subprocess.run([SH, str(self.here / 'orc.sh')] + list(args), cwd=str(self.here), env=env,
                              input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)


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
        on_disk = {'./' + str(p.relative_to(copy)) for p in copy.rglob('*') if p.is_file() and p.name != 'SHA256SUMS'}
        self.assertEqual({x if x.startswith('./') else './' + x for x in listed}, on_disk)
        # Credential-bearing files stay private at rest on the spare.
        self.assertEqual((copy / 'http-state.json').stat().st_mode & 0o077, 0)
        self.assertEqual(copy.stat().st_mode & 0o077, 0)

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
        src.mkdir(parents=True)
        (src / 'alpha').mkdir()
        (src / 'alpha' / 'native.bin').write_bytes(b'native')
        (src / 'alpha.coordination.json').write_text('{}')
        (src / 'backup-copy-run.json').write_text('{"status": "complete"}')
        subprocess.run('find . -type f ! -name SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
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
            (src / 'backup-copy-run.json').write_text('{"status": "partial"}')
            subprocess.run('find . -type f ! -name SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS',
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
        self.rig.same_name(True)
        self.p.service_running()
        result = self.p.run('ship')
        self.assertEqual(result.returncode, 0, text(result))
        (self.p.home / '.fake-systemd-active').unlink()      # the primary goes down
        self.service_on(self.s)
        self.original_runtime = sorted(p.name for p in (self.s.base / 'runtime').iterdir())

    def restores(self):
        return [line for line in self.rig.calls() if ' restore-new ' in line and '--help' not in line]

    def assert_left_as_spare(self):
        self.assertEqual(self.s.role_now(), ['spare', '1'])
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
        """The fake kit answers --same-name exactly as THIS kit's admin.py does. xfail reason: kittrial-9oyn
        (an expected failure until restore-new --same-name is in this kit; the refusal itself is checked by
        test_a_kit_without_same_name_is_refused_before_anything)."""
        self.rig.same_name(KIT_HAS_SAME_NAME)
        self.take_over_works()

    if not KIT_HAS_SAME_NAME:
        test_take_over_end_to_end_on_this_kit = unittest.expectedFailure(test_take_over_end_to_end_on_this_kit)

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
        self.assert_left_as_spare()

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

    def test_not_on_the_primary(self):
        result = self.p.run('drill')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(' restore-new ' in c and '--help' not in c for c in self.rig.calls()))


if __name__ == '__main__':
    unittest.main()
