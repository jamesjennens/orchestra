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
  start) : > "$state" ;;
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

    def service_running(self):
        unit = self.home / '.config' / 'systemd' / 'user' / 'orchestra-office.service'
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text('[Service]\n')
        (self.home / '.fake-systemd-active').write_text('')

    def run(self, *args, stdin=None):
        env = {'PATH': '%s:/usr/bin:/bin' % self.rig.bin, 'HOME': str(self.home), 'LANG': 'C',
               'FAKE_DIR': str(self.rig.fake), 'FAKE_SSH_HOSTS': str(self.rig.hosts),
               'TMPDIR': str(self.rig.tmp)}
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
        self.primary = Machine(self.top, 'primary', self)
        # The spare's folder is the fake ssh host "spare".
        self.spare = Machine(self.hosts, 'spare', self)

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
        self.assertFalse(any(line.startswith('ssh ') for line in self.rig.calls()), self.rig.calls())
        self.assertFalse(any(' backup-copy ' in line for line in self.rig.calls()), self.rig.calls())
        self.assertEqual(self.copies(), [])

    def test_refuses_when_backup_copy_skips_a_project(self):
        # The status gate passed, then backup-copy skipped a project (changed in between): still refused.
        self.rig.projects('alpha', 'beta', skip=('alpha',))
        result = self.ship()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('alpha', result.stderr.decode())
        self.assertFalse(any(line.startswith('ssh ') for line in self.rig.calls()), self.rig.calls())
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


if __name__ == '__main__':
    unittest.main()
