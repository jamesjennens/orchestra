"""kittrial-rzpl: a set-up, a step back and a take-over that can be repeated and forget nothing.

* P1 a prepare that failed at any step is completed by the next prepare, the bd and Dolt settings included;
* P2 a finished runtime is prepared again as today, and with another port it is refused;
* P3 a stop between a program and its receipt does not block the next try; a foreign program is still refused;
* P4 a bd that cannot start here is replaced by the release's other build of the same version; one that starts never is;
* P5 rollback to a release that is damaged or cannot start changes neither link;
* P6 two of install, activate and rollback at once: the second gets one sentence and changes nothing;
* ruling 4: one sentence and exit code 1, no traceback;
* ruling 5: the host rule independent_approval, written through one shared function with the lock and the audit.

The orc.sh side (P1 through setup, P7, P8, P9) is in tests/test_office_orc_sh.py. Everything here runs with
stand-in programs in a temporary folder; nothing needs a real bd or dolt.
"""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_office_release import ReleaseFixture, sha, tar_bytes  # noqa: E402

LINUX = sys.platform.startswith('linux')
MARK = 'prepare.unfinished'
DOLT_SETTINGS = {'metrics.disabled': 'true', 'user.name': 'Orchestra service', 'user.email': 'orchestra@localhost'}

#: A dolt that keeps its global settings where DOLT_ROOT_PATH says, and fails once at a step the control folder names.
FAKE_DOLT = r'''#!@PY@
import json, os, sys
from pathlib import Path
ctl = Path(os.environ['FAKE_CTL'])
with open(str(ctl / 'calls.log'), 'a') as log:
    log.write('dolt ' + ' '.join(sys.argv[1:]) + '\n')
args = sys.argv[1:]
if args[:2] == ['config', '--global']:
    store = Path(os.environ['DOLT_ROOT_PATH']) / '.dolt' / 'config_global.json'
    data = json.loads(store.read_text()) if store.is_file() else {}
    if args[2] == '--get':
        if args[3] in data:
            print(data[args[3]]); sys.exit(0)
        sys.exit(1)
    if args[2] == '--add':
        flag = ctl / ('fail-dolt-' + args[3])
        if flag.exists():
            flag.unlink(); sys.stderr.write('dolt: cannot write the global config (fixture)\n'); sys.exit(1)
        data[args[3]] = args[4]
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(data)); sys.exit(0)
if args[:1] == ['version']:
    print('dolt version 2.2.0'); sys.exit(0)
sys.exit(0)
'''

#: A bd that says its version, unless the control folder says it cannot start (once), and records metrics off.
FAKE_BD = r'''#!@PY@
import os, sys
from pathlib import Path
ctl = Path(os.environ['FAKE_CTL'])
with open(str(ctl / 'calls.log'), 'a') as log:
    log.write('bd ' + ' '.join(sys.argv[1:]) + '\n')
args = sys.argv[1:]
if args[:1] == ['--version']:
    flag = ctl / 'fail-bd-version'
    if flag.exists():
        flag.unlink(); sys.stderr.write("bd: /lib64/libc.so.6: version `GLIBC_2.34' not found (required by bd)\n"); sys.exit(127)
    print('bd version 1.2.2 (fixture)'); sys.exit(0)
if args[:2] == ['metrics', 'off']:
    flag = ctl / 'fail-bd-metrics'
    if flag.exists():
        flag.unlink(); sys.stderr.write('bd: metrics off failed (fixture)\n'); sys.exit(1)
    (Path(os.environ['HOME']) / 'bd-metrics-off').write_text('off\n'); sys.exit(0)
sys.exit(0)
'''


def tree(root, skip=()):
    """Every file and link under ``root`` with its bytes (a link: its target), and every folder."""
    found = {}
    for path in sorted(Path(root).rglob('*')):
        relative = str(path.relative_to(root))
        if any(relative == name or relative.startswith(name + '/') for name in skip):
            continue
        if path.is_symlink():
            found[relative] = ('link', os.readlink(str(path)))
        elif path.is_dir():
            found[relative] = ('dir', oct(path.stat().st_mode & 0o777))
        else:
            found[relative] = ('file', path.read_bytes(), oct(path.stat().st_mode & 0o777), path.stat().st_ino)
    return found


@unittest.skipUnless(LINUX, 'prepare and its stand-in programs are Linux only')
class PrepareAgain(unittest.TestCase):
    """P1 and P2: office_service.py prepare, broken at each of its steps, then run again."""

    STEPS = ('install', 'folders', 'server.json', 'deployment.private.json', 'bd-version',
             'dolt-metrics.disabled', 'dolt-user.name', 'dolt-user.email', 'bd-metrics')

    def setUp(self):
        import office_service
        self.office_service = office_service
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.ctl = self.base/'ctl'
        self.ctl.mkdir()
        self.root = self.base/'runtime'
        self.fail_write = set()
        env = mock.patch.dict(os.environ, {'FAKE_CTL': str(self.ctl), 'HOME': str(self.base/'login-home')})
        env.start()
        self.addCleanup(env.stop)

    def fake_install(self, root, asset_dir=None):
        if (self.ctl/'fail-install').exists():
            (self.ctl/'fail-install').unlink()
            raise SystemExit('bd: archive checksum mismatch (fixture)')
        binaries = root/'bin'
        binaries.mkdir(parents=True, exist_ok=True)
        for name, body in (('bd', FAKE_BD), ('dolt', FAKE_DOLT)):
            if not (binaries/name).exists():
                (binaries/name).write_text(body.replace('@PY@', sys.executable), encoding='utf-8')
                (binaries/name).chmod(0o755)

    def attempt(self, port=13399):
        """prepare once; the error it raised, or None."""
        real_write = self.office_service.admin.atomic_private_write

        def write(path, text):
            if Path(path).name in self.fail_write:
                self.fail_write.discard(Path(path).name)
                raise OSError(28, 'No space left on device (fixture)', str(path))
            return real_write(path, text)
        with mock.patch('office_service.admin.install_binaries', side_effect=self.fake_install), \
                mock.patch('office_service.admin.atomic_private_write', side_effect=write), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                self.office_service.prepare(self.root, port)
            except (Exception, SystemExit) as error:      # noqa: BLE001 - what failed is the test's to judge
                return error
        return None

    def break_at(self, step):
        if step == 'folders':
            self.root.mkdir(exist_ok=True)
            (self.root/'backups').write_text('a file where the folder goes (fixture)')
        elif step in ('server.json', 'deployment.private.json'):
            self.fail_write.add(step)
        else:
            (self.ctl/('fail-' + step)).write_text('')

    def mend(self, step):
        if step == 'folders' and (self.root/'backups').is_file():
            (self.root/'backups').unlink()

    def calls(self):
        path = self.ctl/'calls.log'
        return path.read_text().splitlines() if path.is_file() else []

    def dolt_settings(self):
        store = self.root/'dolt-home'/'.dolt'/'config_global.json'
        return json.loads(store.read_text()) if store.is_file() else {}

    def password(self):
        path = self.root/'deployment.private.json'
        return json.loads(path.read_text()).get('password') if path.is_file() else None

    def assert_finished(self, port=13399):
        self.assertFalse((self.root/MARK).exists(), 'the mark of an unfinished prepare is still there')
        self.assertEqual(self.dolt_settings(), DOLT_SETTINGS, 'the Dolt settings are not all made')
        self.assertTrue((self.root/'home'/'bd-metrics-off').is_file(), 'bd metrics off did not run')
        self.assertEqual(json.loads((self.root/'deployment.private.json').read_text())['port'], port)
        self.assertEqual(json.loads((self.root/'server.json').read_text())['listener']['port'], port)
        for name in ('data', 'projects', 'backups', 'config', 'dolt-home', 'home'):
            self.assertTrue((self.root/name).is_dir(), name)

    def test_p1_a_prepare_broken_at_each_step_is_finished_by_the_next(self):
        for step in self.STEPS:
            with self.subTest(step=step):
                self.tearDown_runtime()
                self.break_at(step)
                failed = self.attempt()
                self.assertIsNotNone(failed, 'prepare did not fail at %s' % step)
                self.assertTrue((self.root/MARK).is_file(), 'a prepare that failed at %s left no mark' % step)
                first_password = self.password()
                self.mend(step)
                again = self.attempt()
                self.assertIsNone(again, 'the second prepare after %s: %s' % (step, again))
                self.assert_finished()
                if first_password is not None:
                    self.assertEqual(self.password(), first_password, 'the password of the first try was not kept')
                before = len(self.calls())
                self.assertIsNone(self.attempt(), 'a finished runtime prepared a third time')
                later = self.calls()[before:]
                self.assertFalse([c for c in later if c.startswith('dolt config') or c == 'bd metrics off'],
                                 'a finished runtime was set up again: %s' % later)

    def tearDown_runtime(self):
        import shutil
        shutil.rmtree(str(self.root), ignore_errors=True)
        for flag in self.ctl.glob('fail-*'):
            flag.unlink()
        self.fail_write.clear()

    def test_p1_a_prepare_that_failed_at_dolt_config_takes_another_port_next(self):
        self.break_at('dolt-user.name')
        self.assertIsNotNone(self.attempt(13399))
        password = self.password()
        self.assertIsNone(self.attempt(13411), 'another port after a failed dolt config was refused')
        self.assert_finished(13411)
        self.assertEqual(self.password(), password)

    def test_answer7_an_empty_answer_or_another_value_of_get_counts_as_missing(self):
        """Answer 7: not the exit code of `dolt config --global --get` alone."""
        self.assertIsNone(self.attempt())
        store = self.root/'dolt-home'/'.dolt'/'config_global.json'
        data = json.loads(store.read_text())
        data['user.name'] = ''                                  # --get answers nothing, with exit code 0
        data['user.email'] = 'someone@else.invalid'             # --get answers another value
        store.write_text(json.dumps(data))
        (self.root/MARK).write_text('unfinished (fixture)\n')
        before = len(self.calls())
        self.assertIsNone(self.attempt())
        self.assert_finished()
        added = [c for c in self.calls()[before:] if c.startswith('dolt config --global --add')]
        self.assertEqual(added, ['dolt config --global --add user.name Orchestra service',
                                 'dolt config --global --add user.email orchestra@localhost'])

    def test_p1_another_port_is_refused_once_something_is_in_the_runtime(self):
        self.break_at('bd-metrics')
        self.assertIsNotNone(self.attempt(13399))
        (self.root/'projects'/'alpha').mkdir()
        refused = self.attempt(13411)
        self.assertIsInstance(refused, ValueError)
        self.assertIn('13399', str(refused))
        self.assertTrue((self.root/MARK).is_file())
        self.assertEqual(json.loads((self.root/'deployment.private.json').read_text())['port'], 13399)

    def test_p1_run_and_health_refuse_an_unfinished_runtime_with_one_sentence(self):
        self.break_at('bd-version')
        self.assertIsNotNone(self.attempt())
        self.assertTrue((self.root/MARK).is_file(), 'no mark after a failed prepare')
        config = self.base/'office.json'
        config.write_text('{"schema_version":1}')
        for argv in (['health', '--root', str(self.root), '--port', '10999'],
                     ['run', '--root', str(self.root), '--config', str(config), '--logs', str(self.base/'logs'),
                      '--port', '10999', '--stop-seconds', '1']):
            with self.subTest(action=argv[0]):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = self.office_service.main(argv)
                self.assertEqual(code, 1)
                lines = [line for line in err.getvalue().splitlines() if line.strip()]
                self.assertEqual(len(lines), 1, err.getvalue())
                self.assertIn('did not finish', lines[0])
                self.assertIn('prepare', lines[0])

    def test_p2_a_finished_runtime_is_prepared_again_as_today(self):
        self.assertIsNone(self.attempt())
        self.assert_finished()
        # As a runtime looks after an operator switched a rule: compact JSON, not the indented form of prepare.
        cfg = json.loads((self.root/'deployment.private.json').read_text())
        (self.root/'deployment.private.json').write_text(json.dumps(cfg))
        (self.root/MARK).exists() and (self.root/MARK).unlink()
        before, calls = tree(self.root, skip=('home',)), len(self.calls())
        self.assertIsNone(self.attempt())
        self.assertEqual(tree(self.root, skip=('home',)), before, 'a finished runtime was rewritten')
        self.assertEqual([c for c in self.calls()[calls:] if not c.startswith('bd --version')], [])
        refused = self.attempt(13411)
        self.assertIsInstance(refused, ValueError, 'another port was taken by a finished runtime')
        self.assertEqual(tree(self.root, skip=('home',)), before)

    def test_p2_a_runtime_of_today_without_the_mark_counts_as_finished(self):
        """Every runtime prepared before this change: deployment.private.json, no mark."""
        self.root.mkdir()
        (self.root/'deployment.private.json').write_text(json.dumps(
            {'schema': 1, 'port': 13399, 'unit': 'office-foreground', 'password': 'disposable-only'}))
        (self.root/'server.json').write_text('{}')
        before = tree(self.root, skip=('home', 'bin'))
        self.assertIsNone(self.attempt())
        self.assertEqual(tree(self.root, skip=('home', 'bin')), before)
        self.assertFalse([c for c in self.calls() if c.startswith('dolt config') or c == 'bd metrics off'])


class PinnedArchives:
    """Two pinned builds of bd 1.2.2 as stand-ins: the release one cannot start here, the static one can."""

    CANNOT = b"#!/bin/sh\necho \"bd: /lib64/libc.so.6: version \\`GLIBC_2.34' not found (required by bd)\" >&2\nexit 127\n"
    STARTS = b'#!/bin/sh\necho "bd version 1.2.2 (fixture)"\n'
    DOLT = b'#!/bin/sh\necho "dolt version 2.2.0"\n'

    def pins(self, release=None, static=None, dolt=None):
        import bootstrap
        self.bootstrap = bootstrap
        self.release = tar_bytes('bd', self.CANNOT if release is None else release, mode=0o755)
        self.static = tar_bytes('bd', self.STARTS if static is None else static, mode=0o755)
        self.dolt = tar_bytes('bin/dolt', self.DOLT if dolt is None else dolt, mode=0o755)
        self.lock = {'bd': {'version': '1.2.2', 'sha256': sha(self.release), 'member': 'bd', 'url': 'http://127.0.0.1:9/none'},
                     'bd_static': {'version': '1.2.2', 'sha256': sha(self.static), 'member': 'bd'},
                     'dolt': {'version': '2.2.0', 'sha256': sha(self.dolt), 'member': 'bin/dolt', 'url': 'http://127.0.0.1:9/none'}}

    def assets(self, folder, bd):
        folder.mkdir(parents=True, exist_ok=True)
        (folder/'bd.tar.gz').write_bytes(bd)
        (folder/'dolt.tar.gz').write_bytes(self.dolt)
        return folder

    def lock_patch(self):
        real = Path.read_text
        lock, here = self.lock, Path(self.bootstrap.__file__).parent

        def read_text(path, *args, **kwargs):
            if Path(path).name == 'versions.json' and Path(path).parent == here:
                return json.dumps(lock)
            return real(path, *args, **kwargs)
        return mock.patch.object(Path, 'read_text', read_text)

    def install(self, root, assets):
        """bootstrap.install once: (what it printed, the SystemExit it raised or None)."""
        printed = io.StringIO()
        with self.lock_patch(), contextlib.redirect_stdout(printed):
            try:
                self.bootstrap.install(root, asset_dir=assets)
            except SystemExit as error:
                return printed.getvalue(), error
        return printed.getvalue(), None

    def receipt(self, root, name='bd'):
        return json.loads((root/'bin'/(name + '.receipt.json')).read_text())


@unittest.skipUnless(LINUX, 'bootstrap installs Linux binaries only')
class ProgramAndReceipt(PinnedArchives, unittest.TestCase):
    """P3: a stop between a program and its receipt."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.pins(release=self.STARTS, static=self.STARTS + b'# static\n')
        self.root = self.base/'runtime'

    def test_p3_a_program_without_its_receipt_gets_it_when_it_is_the_program_of_the_archive(self):
        assets = self.assets(self.base/'vendor', self.release)
        said, error = self.install(self.root, assets)
        self.assertIsNone(error, said)
        receipt = self.receipt(self.root)
        (self.root/'bin'/'bd.receipt.json').unlink()          # the stop came between the program and its receipt
        said, error = self.install(self.root, assets)
        self.assertIsNone(error, 'the next try was refused: %s' % error)
        self.assertEqual(self.receipt(self.root), receipt)
        said, error = self.install(self.root, assets)
        self.assertIsNone(error)
        self.assertIn('bd: verified existing 1.2.2', said)

    def test_p3_a_foreign_program_without_a_receipt_is_still_refused(self):
        assets = self.assets(self.base/'vendor', self.release)
        self.assertIsNone(self.install(self.root, assets)[1])
        (self.root/'bin'/'bd.receipt.json').unlink()
        (self.root/'bin'/'bd').write_bytes(b'#!/bin/sh\necho somebody else\n')
        said, error = self.install(self.root, assets)
        self.assertIsNotNone(error, 'a foreign program was given a receipt')
        self.assertIn('Refusing to replace unmanaged binary', str(error))
        self.assertFalse((self.root/'bin'/'bd.receipt.json').exists())
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), b'#!/bin/sh\necho somebody else\n')

    def test_p3_the_program_of_the_other_pin_without_a_receipt_is_refused_when_that_archive_is_not_at_hand(self):
        assets = self.assets(self.base/'vendor', self.release)
        self.assertIsNone(self.install(self.root, assets)[1])
        (self.root/'bin'/'bd.receipt.json').unlink()
        (self.root/'bin'/'bd').write_bytes(self.STARTS + b'# static\n')    # the static build, but the release one is at hand
        self.assertIsNotNone(self.install(self.root, assets)[1])


@unittest.skipUnless(LINUX, 'bootstrap installs Linux binaries only')
class OtherBuildOfBd(PinnedArchives, unittest.TestCase):
    """P4: the release bd cannot start here; the next release brings the static build of the same version."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.pins()
        self.root = self.base/'runtime'
        self.first = self.assets(self.base/'release-1', self.release)
        self.second = self.assets(self.base/'release-2', self.static)

    def test_p4_a_bd_that_cannot_start_is_replaced_by_the_other_build_that_starts(self):
        self.assertIsNone(self.install(self.root, self.first)[1])
        self.assertEqual(self.receipt(self.root)['pin'], 'bd')
        said, error = self.install(self.root, self.second)
        self.assertIsNone(error, said)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.STARTS, 'the bd that cannot start was kept')
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')
        self.assertEqual(self.receipt(self.root)['binary_sha256'], hashlib.sha256(self.STARTS).hexdigest())
        self.assertIn('replaced', said)
        self.assertEqual(self.install(self.root, self.second)[1], None)      # and the next prepare verifies it

    def test_p4_a_bd_that_starts_is_never_replaced(self):
        self.assertIsNone(self.install(self.root, self.second)[1])            # the static one, which starts
        third = self.assets(self.base/'release-3', self.release)
        said, error = self.install(self.root, third)
        self.assertIsNone(error, said)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.STARTS)
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')

    def test_p4_a_release_bd_that_starts_is_kept_when_the_static_one_comes(self):
        self.pins(release=self.STARTS + b'# release\n')
        first = self.assets(self.base/'release-a', self.release)
        second = self.assets(self.base/'release-b', self.static)
        self.assertIsNone(self.install(self.root, first)[1])
        said, error = self.install(self.root, second)
        self.assertIsNone(error, said)
        self.assertEqual(self.receipt(self.root)['pin'], 'bd')
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.STARTS + b'# release\n')

    def test_p4_the_new_one_is_tried_before_the_old_one_goes(self):
        self.pins(static=self.CANNOT + b'# static, which cannot start either\n')
        first = self.assets(self.base/'release-a', self.release)
        second = self.assets(self.base/'release-b', self.static)
        self.assertIsNone(self.install(self.root, first)[1])
        said, error = self.install(self.root, second)
        self.assertIsNone(error, said)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.CANNOT)
        self.assertEqual(self.receipt(self.root)['pin'], 'bd')
        self.assertEqual(sorted(p.name for p in (self.root/'bin').iterdir()),
                         ['bd', 'bd.receipt.json', 'dolt', 'dolt.receipt.json'])

    def test_p4_nothing_is_replaced_while_a_service_holds_the_runtime(self):
        self.assertIsNone(self.install(self.root, self.first)[1])
        fd = os.open(str(self.root/'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        said, error = self.install(self.root, self.second)
        self.assertIsNone(error, said)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.CANNOT)
        self.assertIn('a service holds this runtime', said)
        fcntl.flock(fd, fcntl.LOCK_UN)
        said, error = self.install(self.root, self.second)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.STARTS, said)

    def test_p4_a_stop_between_the_new_program_and_its_receipt_does_not_block(self):
        self.assertIsNone(self.install(self.root, self.first)[1])
        (self.root/'bin'/'bd').write_bytes(self.STARTS)            # the new program is in place, its receipt is not
        said, error = self.install(self.root, self.second)
        self.assertIsNone(error, 'refused after a stop between the new bd and its receipt: %s' % error)
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')

    def test_p4_prepare_fails_on_the_release_bd_and_the_next_prepare_with_the_static_build_finishes(self):
        """Addition 1, the second case for ruling 1."""
        import office_service
        ctl = self.base/'ctl'
        ctl.mkdir()
        self.pins(dolt=FAKE_DOLT.replace('@PY@', sys.executable).encode())      # a dolt that keeps its settings
        self.first = self.assets(self.base/'release-1', self.release)
        self.second = self.assets(self.base/'release-2', self.static)
        assets = {'now': self.first}

        def install(root, asset_dir=None):
            with self.lock_patch():
                self.bootstrap.install(root, asset_dir=assets['now'])
        with mock.patch.dict(os.environ, {'FAKE_CTL': str(ctl)}), \
                mock.patch('office_service.admin.install_binaries', side_effect=install), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as failed:
                office_service.prepare(self.root, 13399)
            self.assertIn('cannot start', str(failed.exception))
            self.assertTrue((self.root/MARK).is_file(), 'no mark after the failed prepare')
            assets['now'] = self.second
            try:
                office_service.prepare(self.root, 13399)
                error = None
            except (Exception, SystemExit) as raised:          # noqa: BLE001
                error = raised
        self.assertIsNone(error, 'the prepare with the static build: %s' % error)
        self.assertFalse((self.root/MARK).exists())
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')
        store = self.root/'dolt-home'/'.dolt'/'config_global.json'
        self.assertEqual(json.loads(store.read_text()) if store.is_file() else {}, DOLT_SETTINGS)


def held(path):
    """Hold ``path`` with flock, as another install, activate or rollback would."""
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def one_sentence(test, result):
    """Exit 1, one line on stderr, no traceback and no bare error number."""
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    test.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    test.assertNotIn('Traceback', result.stderr)
    test.assertEqual(len(lines), 1, result.stderr)
    test.assertNotRegex(lines[0], r'\[Errno \d+\]')
    return lines[0]


@unittest.skipUnless(LINUX, 'Linux release install only')
class StepBack(ReleaseFixture):
    """P5 and P6, and ruling 4 for office_release.py."""

    def two_installed(self):
        first = self.build('build-a')
        root = self.base/'installation'
        self.install(first, root)
        (self.repo/'client.py').write_text('print(2)\n', encoding='utf-8')
        self.commit()
        second = self.build('build-b')
        self.install(second, root)
        return root, first, second

    def install(self, archive, root, expect=0):
        result = self.run_tool('install', '--archive', archive, '--sha256', sha(archive.read_bytes()),
                               '--install-root', root)
        self.assertEqual(result.returncode, expect, result.stderr + result.stdout)
        return result

    def links(self, root):
        return tuple(os.readlink(str(root/name)) if (root/name).is_symlink() else None for name in ('current', 'previous'))

    def damage(self, root, how):
        release = root/'releases'/'build-a'
        if how == 'python-cannot-load-the-service':
            python = release/'python-runtime'/'bin'/'python3'
            python.write_text('#!/bin/sh\nif [ "$1" = -c ]; then echo "ModuleNotFoundError: No module named \'admin\'" >&2; '
                              'exit 1; fi\necho Python 3.10.0\n')
            python.chmod(0o755)
        elif how == 'python-missing':
            (release/'python-runtime'/'bin'/'python3').unlink()
        elif how == 'bd-cannot-start':
            (release/'kit'/'vendor'/'bd.tar.gz').write_bytes(b'cut short')
        elif how == 'manifest-damaged':
            (release/'manifest.json').write_text('[]')
        elif how == 'python-too-old':
            python = release/'python-runtime'/'bin'/'python3'
            python.write_text('#!/bin/sh\necho Python 3.6.8\n')
            python.chmod(0o755)

    def test_p5_rollback_to_a_release_that_is_damaged_or_cannot_start_changes_neither_link(self):
        for how in ('python-cannot-load-the-service', 'python-missing', 'bd-cannot-start', 'manifest-damaged',
                    'python-too-old'):
            with self.subTest(damage=how):
                import shutil
                shutil.rmtree(str(self.base/'installation'), ignore_errors=True)
                shutil.rmtree(str(self.base/'installed-interfaces'), ignore_errors=True)
                for name in ('build-a.tar.gz', 'build-b.tar.gz'):
                    (self.base/name).exists() and (self.base/name).unlink()
                self.repo_reset()
                root, first, second = self.two_installed()
                before = self.links(root)
                self.damage(root, how)
                back = self.run_tool('rollback', '--install-root', root)
                self.assertEqual(self.links(root), before, 'rollback switched to a broken release (%s)' % how)
                line = one_sentence(self, back)
                self.assertIn('build-a', line)
                self.assertIn('activate --release', line)

    def repo_reset(self):
        (self.repo/'client.py').write_text('pass\n', encoding='utf-8')
        self.commit()

    def test_p5_a_whole_release_is_still_gone_back_to(self):
        root, first, second = self.two_installed()
        back = self.run_tool('rollback', '--install-root', root)
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assertEqual(self.links(root), ('releases/build-a', 'releases/build-b'))

    def test_p6_a_second_install_activate_or_rollback_gets_one_sentence_and_changes_nothing(self):
        root, first, second = self.two_installed()
        (self.repo/'client.py').write_text('print(3)\n', encoding='utf-8')
        self.commit()
        third = self.build('build-c')
        fd = held(root/'.office-release.lock')
        before = (self.links(root), sorted(p.name for p in (root/'releases').iterdir()))
        for argv in (('install', '--archive', third, '--sha256', sha(third.read_bytes()), '--install-root', root),
                     ('activate', '--install-root', root, '--release', 'build-a'),
                     ('rollback', '--install-root', root)):
            with self.subTest(action=argv[0]):
                result = self.run_tool(*argv)
                line = one_sentence(self, result)
                self.assertIn('another', line.lower())
                self.assertIn('running', line)
                self.assertEqual((self.links(root), sorted(p.name for p in (root/'releases').iterdir())), before)
        os.close(fd)
        result = self.run_tool('install', '--archive', third, '--sha256', sha(third.read_bytes()), '--install-root', root)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_r4_an_archive_cut_short_with_its_checksum_is_one_sentence(self):
        archive = self.build('build-a')
        short = self.base/'short.tar.gz'
        short.write_bytes(archive.read_bytes()[:len(archive.read_bytes()) // 2])
        result = self.run_tool('install', '--archive', short, '--sha256', sha(short.read_bytes()),
                               '--install-root', self.base/'installation')
        line = one_sentence(self, result)
        self.assertIn('cut short', line)

    def test_r4_a_missing_archive_is_one_sentence(self):
        result = self.run_tool('install', '--archive', self.base/'no-such.tar.gz', '--sha256', '0' * 64,
                               '--install-root', self.base/'installation')
        line = one_sentence(self, result)
        self.assertIn('no-such.tar.gz', line)

    def test_r4_a_missing_install_root_is_one_sentence_for_activate_rollback_and_verify(self):
        missing = self.base/'no-such-installation'
        for argv in (('activate', '--install-root', missing, '--release', 'build-a'),
                     ('rollback', '--install-root', missing), ('verify', '--install-root', missing)):
            with self.subTest(action=argv[0]):
                line = one_sentence(self, self.run_tool(*argv))
                self.assertIn('does not exist', line)
                self.assertFalse(missing.exists(), '%s made the install root' % argv[0])

    @unittest.skipIf(os.geteuid() == 0, 'root may write anywhere')
    def test_r4_a_folder_without_the_right_to_write_is_one_sentence(self):
        archive = self.build('build-a')
        locked = self.base/'locked'
        locked.mkdir()
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        for root in (locked, locked/'installation'):
            with self.subTest(root=root.name):
                line = one_sentence(self, self.run_tool('install', '--archive', archive, '--sha256',
                                                        sha(archive.read_bytes()), '--install-root', root))
                self.assertIn('may not write', line)

    def test_r4_two_installs_at_once_one_says_another_is_running(self):
        """Addition 1: one of two installs at the same moment ended with "Directory not empty"."""
        archive = self.build('build-a')
        root = self.base/'installation'
        env = dict(os.environ, TMPDIR=str(self.scratch))
        command = [sys.executable, str(ROOT/'tools'/'office_release.py'), 'install', '--archive', str(archive),
                   '--sha256', sha(archive.read_bytes()), '--install-root', str(root)]
        for _ in range(3):
            import shutil
            shutil.rmtree(str(root), ignore_errors=True)
            both = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
                    for _ in range(2)]
            said = [process.communicate(timeout=300) for process in both]
            codes = [process.returncode for process in both]
            for (out, err), code in zip(said, codes):
                self.assertNotIn('Directory not empty', err)
                self.assertNotIn('Traceback', err)
                if code:
                    self.assertEqual(code, 1, err)
            self.assertIn(0, codes, said)
            self.assertEqual(self.links(root)[0], 'releases/build-a')


@unittest.skipUnless(LINUX, 'Linux only')
class PlainErrors(unittest.TestCase):
    """Ruling 4 for office_service.py and tools/office_verify.py."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def run_script(self, script, *args):
        return subprocess.run([sys.executable, str(ROOT/script), *map(str, args)], capture_output=True, text=True,
                              cwd=str(self.base), env=dict(os.environ, TMPDIR=str(self.base)), timeout=120)

    def test_r4_a_relative_root_is_one_sentence_for_every_command_of_office_service(self):
        for argv in (('health', '--root', 'runtime'), ('prepare', '--root', 'runtime'),
                     ('run', '--root', 'runtime', '--config', 'office.json', '--logs', 'logs')):
            with self.subTest(action=argv[0]):
                line = one_sentence(self, self.run_script('office_service.py', *argv))
                self.assertIn('runtime', line)
                self.assertFalse((self.base/'runtime').exists())

    def test_r4_office_verify_with_an_install_root_that_does_not_exist(self):
        line = one_sentence(self, self.run_script('tools/office_verify.py', '--install-root', self.base/'nothing',
                                                  '--root', self.base/'runtime', '--port', '10999'))
        self.assertIn('nothing', line)

    @unittest.skipIf(os.geteuid() == 0, 'root may write anywhere')
    def test_r4_prepare_in_a_folder_without_the_right_to_write(self):
        locked = self.base/'locked'
        locked.mkdir()
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        line = one_sentence(self, self.run_script('office_service.py', 'prepare', '--root', locked/'runtime'))
        self.assertIn('may not write', line)


@unittest.skipUnless(LINUX, 'Linux only')
class ApprovalRule(unittest.TestCase):
    """Ruling 5: admin.py installation-rule and coordinator-rules write the rule through one function."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/'runtime'
        self.root.mkdir()
        (self.root/'deployment.private.json').write_text(json.dumps(
            {'schema': 1, 'port': 13399, 'unit': 'office-foreground', 'password': 'disposable-only'}))

    def admin(self, *args):
        return subprocess.run([sys.executable, str(ROOT/'admin.py'), '--root', str(self.root), *args],
                              capture_output=True, text=True, timeout=120,
                              env=dict(os.environ, TMPDIR=str(self.root.parent), HOME=str(self.root.parent)))

    def deployment(self):
        return json.loads((self.root/'deployment.private.json').read_text())

    def test_r5_the_host_switches_it_on_with_the_audit_entry_and_no_operator(self):
        import pwd
        user = pwd.getpwuid(os.geteuid()).pw_name
        result = self.admin('installation-rule', 'on', '--rule', 'independent_approval', '--by', 'orc.sh setup')
        self.assertEqual(result.returncode, 0, result.stderr)
        cfg = self.deployment()
        self.assertIs(cfg.get('independent_approval'), True)
        audit = cfg.get('coordinator_rules_audit') or []
        self.assertEqual(len(audit), 1, cfg)
        self.assertEqual(audit[0]['rule'], 'independent_approval')
        self.assertEqual(audit[0]['action'], 'on')
        self.assertIs(audit[0]['previous'], False)
        self.assertIn('orc.sh setup', audit[0]['actor'])
        self.assertIn(user, audit[0]['actor'])
        again = self.admin('installation-rule', 'on', '--rule', 'independent_approval', '--by', 'orc.sh start')
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.deployment()['coordinator_rules_audit']), 1, 'a switch that changed nothing wrote')
        status = self.admin('installation-rule', 'status', '--rule', 'independent_approval')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIs(json.loads(status.stdout)['on'], True)

    def test_r5_the_host_never_switches_it_off_and_knows_only_this_rule(self):
        for argv in (('installation-rule', 'off', '--rule', 'independent_approval', '--by', 'orc.sh start'),
                     ('installation-rule', 'on', '--rule', 'coordinator_writes', '--by', 'orc.sh start')):
            with self.subTest(argv=argv):
                self.assertNotEqual(self.admin(*argv).returncode, 0)
        self.assertNotIn('independent_approval', self.deployment())
        self.assertNotIn('coordinator_writes', self.deployment())

    def test_r5_one_function_writes_the_rule_for_the_host_and_for_an_operator(self):
        import admin
        self.assertTrue(callable(getattr(admin, 'coordinator_rule_write', None)), 'no shared writer of the rules')
        cfg = self.deployment()
        cfg['operators'] = ['opsone']
        (self.root/'deployment.private.json').write_text(json.dumps(cfg))
        calls = []
        real = admin.coordinator_rule_write

        def counted(*args, **kwargs):
            calls.append(args[1:3])
            return real(*args, **kwargs)
        with mock.patch.object(admin, 'coordinator_rule_write', side_effect=counted), \
                contextlib.redirect_stdout(io.StringIO()):
            admin.installation_rule_command(self.root, 'on', 'independent_approval', 'orc.sh take-over')
            admin.coordinator_rules_switch(self.root, 'off', 'independent_approval', 'opsone')
        self.assertEqual(calls, [('independent_approval', True), ('independent_approval', False)])
        audit = self.deployment()['coordinator_rules_audit']
        self.assertEqual([entry['action'] for entry in audit], ['on', 'off'])
        self.assertEqual(audit[1]['actor'], 'opsone')

    def test_r5_the_switch_takes_the_deployment_lock(self):
        import admin
        with admin.deployment_config_lock(self.root):
            with mock.patch.object(admin, 'DEPLOYMENT_LOCK_WAIT_SECONDS', 0.3):
                result = self.admin('installation-rule', 'on', '--rule', 'independent_approval', '--by', 'orc.sh setup')
        # The child has its own wait: it must not have written while the lock was held here.
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn('independent_approval', self.deployment())


if __name__ == '__main__':
    unittest.main()
