"""kittrial-rzpl: a set-up, a step back and a take-over that can be repeated and forget nothing.

* P1 a prepare that failed at any step is completed by the next prepare, the bd and Dolt settings included;
* P2 a finished runtime is prepared again as today, and with another port it is refused;
* P3 a stop between a program and its receipt does not block the next try; a foreign program is still refused;
* P4 a bd that cannot start here is replaced by the release's other build of the same version; one that starts never is;
* P5 rollback to a release that is damaged or cannot start changes neither link;
* P6 two of install, activate and rollback at once: the second gets one sentence and changes nothing;
* ruling 4: one sentence and exit code 1, no traceback;
* ruling 5: the host rule independent_approval, written through one shared function with the lock and the audit.

Round 3 (r3p..: its properties and points, r3m..: mutants of the review before): the second look under the service's
lock, an end for every trial of bd, a trial that cannot be made, and nothing changed through a link.
Its addition (r3a..: its points): only the program that was read and tried is replaced, a slow program is never called
one that cannot start, and versions.json without a member. Its third addition (r3a3_N..: its points, 14 is what older
changes of the code went through without a test).

The orc.sh side (P1 through setup, P7, P8, P9) is in tests/test_office_orc_sh.py. Everything here runs with
stand-in programs in a temporary folder; nothing needs a real bd or dolt.
"""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import fcntl
except ImportError:                 # Windows: the module loads, and its classes are skipped
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_office_release import ReleaseFixture, sha, tar_bytes  # noqa: E402

LINUX = sys.platform.startswith('linux')
AS_ROOT = hasattr(os, 'geteuid') and os.geteuid() == 0      # asked in skip decorators, on every platform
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
        for folder in ('projects', 'data'):                      # one of the two is enough
            with self.subTest(folder=folder):
                (self.root/folder/'alpha').mkdir()
                refused = self.attempt(13411)
                self.assertIsInstance(refused, ValueError)
                self.assertIn('13399', str(refused))
                self.assertTrue((self.root/MARK).is_file())
                self.assertEqual(json.loads((self.root/'deployment.private.json').read_text())['port'], 13399)
                (self.root/folder/'alpha').rmdir()

    def test_m4_a_mark_that_is_a_link_to_nowhere_still_says_unfinished(self):
        self.assertIsNone(self.attempt())
        (self.root/MARK).symlink_to(self.base/'nowhere')
        self.assertIn('did not finish', str(self.office_service.unfinished(self.root)))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = self.office_service.main(['health', '--root', str(self.root), '--port', '10999'])
        self.assertEqual(code, 1)
        self.assertIn('did not finish', err.getvalue())
        refused = self.attempt()
        self.assertIsInstance(refused, ValueError)
        self.assertIn('is not a file of this kit', str(refused))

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


def no_raw_error(test, text):
    """No answer shows a traceback or a bare error number."""
    test.assertNotIn('Traceback', text)
    test.assertNotRegex(text, r'\[Errno -?\d+\]')


@unittest.skipUnless(LINUX, 'bootstrap installs Linux binaries only')
class BootstrapRig(PinnedArchives, unittest.TestCase):
    """bootstrap.install in this process; no tests of its own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.pins()
        self.root = self.base/'runtime'
        self.first = self.assets(self.base/'release-1', self.release)
        self.second = self.assets(self.base/'release-2', self.static)

    def attempt(self, assets):
        """As install, and any other exception is the answer too: (what it printed, the exception or None)."""
        printed = io.StringIO()
        with self.lock_patch(), contextlib.redirect_stdout(printed):
            try:
                self.bootstrap.install(self.root, asset_dir=assets)
            except (Exception, SystemExit) as error:           # noqa: BLE001 - what it raised is the test's to judge
                return printed.getvalue(), error
        return printed.getvalue(), None

    def refused(self, assets):
        said, error = self.attempt(assets)
        self.assertIsInstance(error, SystemExit, 'not refused with a sentence: %r %s' % (error, said))
        no_raw_error(self, str(error))
        self.assertEqual(len(str(error).splitlines()), 1, error)
        return str(error)

    def slow(self, *names):
        """The programs called ``names`` do not answer in time: subprocess.run says so without the wait."""
        real = subprocess.run

        def run(command, *args, **kwargs):
            if Path(str(command[0])).name in names and list(command[1:]) == ['--version']:
                raise subprocess.TimeoutExpired(command, kwargs.get('timeout'))
            return real(command, *args, **kwargs)
        return mock.patch.object(subprocess, 'run', run)


class SlowBd(BootstrapRig):
    """Round 2, P1: three answers of a bd that is tried. Only "cannot start" replaces."""

    def test_p1_a_bd_that_does_not_answer_in_time_is_kept(self):
        self.assertIsNone(self.attempt(self.first)[1])
        before = tree(self.root)
        with self.slow('bd'):
            said = self.refused(self.second)
        self.assertEqual(tree(self.root), before, 'a bd that is only slow was replaced')
        for words in ('bd did not answer', '60 seconds', 'nothing was replaced'):
            self.assertIn(words, said)

    def test_p1_a_new_bd_that_does_not_answer_in_time_replaces_nothing(self):
        self.assertIsNone(self.attempt(self.first)[1])
        before = tree(self.root)
        with self.slow('.bd.new'):
            said = self.refused(self.second)
        after = tree(self.root)
        after.pop('office-service.lock', None)
        self.assertEqual(after, before)
        for words in ('bd did not answer', '60 seconds', 'nothing was replaced'):
            self.assertIn(words, said)

    def test_p1_a_machine_without_room_for_a_process_says_nothing_about_bd(self):
        self.assertIsNone(self.attempt(self.first)[1])
        before = tree(self.root)
        real = subprocess.run

        def run(command, *args, **kwargs):
            if Path(str(command[0])).name == 'bd':
                raise OSError(11, 'Resource temporarily unavailable (fixture)')
            return real(command, *args, **kwargs)
        with mock.patch.object(subprocess, 'run', run):
            said = self.refused(self.second)
        self.assertEqual(tree(self.root), before, 'a bd that could not be tried was replaced')
        self.assertIn('bd did not answer', said)
        self.assertNotIn('60 seconds', said)

    def test_p1_the_try_leaves_the_runtime_as_it_was_its_times_too(self):
        self.pins(release=self.STARTS + b'# release\n')
        first = self.assets(self.base/'release-a', self.release)
        second = self.assets(self.base/'release-b', self.static)
        self.assertIsNone(self.attempt(first)[1])

        def times():
            return {str(p): p.lstat().st_mtime_ns for p in [self.root] + sorted(self.root.rglob('*'))}
        old = 1_600_000_000
        for path in [self.root] + sorted(self.root.rglob('*')):
            os.utime(str(path), (old, old))
        before = times()
        self.assertIsNone(self.attempt(second)[1])            # the old bd is tried, and starts
        self.assertEqual(times(), before)

    def test_m1_the_other_build_of_another_version_replaces_nothing(self):
        self.lock['bd_static']['version'] = '1.2.3'
        self.assertIsNone(self.attempt(self.first)[1])
        before = tree(self.root)
        said, error = self.attempt(self.second)
        self.assertIsNone(error, said)
        self.assertEqual(tree(self.root), before, 'bd 1.2.2 was replaced by a bd of another version')


class ServiceLockDuringReplacement(BootstrapRig):
    """Round 2, P3: office-service.lock is held from the first look until the receipt is written."""

    def test_p3_the_lock_is_held_at_every_step_of_a_replacement(self):
        self.assertIsNone(self.attempt(self.first)[1])
        lock = self.root/'office-service.lock'
        self.assertFalse(lock.exists())
        steps = []

        def look(step):
            free = True
            if lock.is_file():
                fd = os.open(str(lock), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    free = False
                finally:
                    os.close(fd)
            steps.append((step, 'free' if free else 'held'))
        real_replace, real_run = os.replace, subprocess.run

        def replace(source, target, *args, **kwargs):
            look('before ' + Path(str(target)).name)
            done = real_replace(source, target, *args, **kwargs)
            look('after ' + Path(str(target)).name)
            return done

        def run(command, *args, **kwargs):
            if Path(str(command[0])).name == '.bd.new':
                look('try')
            return real_run(command, *args, **kwargs)
        with mock.patch.object(os, 'replace', replace), mock.patch.object(subprocess, 'run', run):
            said, error = self.attempt(self.second)
        self.assertIsNone(error, said)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.STARTS)
        self.assertEqual(steps, [('try', 'held'), ('before bd', 'held'), ('after bd', 'held'),
                                 ('before bd.receipt.json', 'held'), ('after bd.receipt.json', 'held')])
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
        steps.clear()
        look('end')
        self.assertEqual(steps, [('end', 'free')])


class NoLinkIsFollowed(BootstrapRig):
    """Round 2, P4: a link, or anything that is no regular file, gets no receipt and is refused."""

    def test_p4_a_link_in_the_place_of_a_program_is_refused(self):
        body = {'bd': self.STARTS, 'dolt': self.DOLT}
        for name in ('bd', 'dolt'):
            for how in ('to the right bytes', 'to nowhere', 'with a valid receipt'):
                with self.subTest(program=name, link=how):
                    import shutil
                    shutil.rmtree(str(self.root), ignore_errors=True)
                    self.assertIsNone(self.attempt(self.second)[1])
                    program, receipt = self.root/'bin'/name, self.root/'bin'/(name + '.receipt.json')
                    program.unlink()
                    if how != 'with a valid receipt':
                        receipt.unlink()
                    outside = self.base/('outside-' + name)
                    outside.write_bytes(body[name])
                    outside.chmod(0o755)
                    program.symlink_to(self.base/'nowhere' if how == 'to nowhere' else outside)
                    before = tree(self.root)
                    self.assertIn('symbolic link', self.refused(self.second))
                    self.assertEqual(tree(self.root), before)
                    self.assertFalse((self.base/'nowhere').exists())

    def test_p4_a_link_in_the_place_of_a_receipt_is_refused(self):
        self.assertIsNone(self.attempt(self.second)[1])
        receipt = self.root/'bin'/'bd.receipt.json'
        outside = self.base/'outside.json'
        os.replace(str(receipt), str(outside))
        for target in (outside, self.base/'nowhere'):
            with self.subTest(target=target.name):
                if os.path.lexists(str(receipt)):
                    receipt.unlink()
                receipt.symlink_to(target)
                before = tree(self.root)
                self.assertIn('symbolic link', self.refused(self.second))
                self.assertEqual(tree(self.root), before)

    def test_p4_a_folder_or_a_socket_in_the_place_of_a_program_is_refused(self):
        import socket
        for how in ('folder', 'socket'):
            with self.subTest(what=how):
                import shutil
                shutil.rmtree(str(self.root), ignore_errors=True)
                (self.root/'bin').mkdir(parents=True)
                if how == 'folder':
                    (self.root/'bin'/'bd').mkdir()
                else:
                    here = os.getcwd()
                    os.chdir(str(self.root/'bin'))                       # a socket's path is short
                    try:
                        with socket.socket(socket.AF_UNIX) as made:
                            made.bind('bd')
                    finally:
                        os.chdir(here)
                self.assertIn('not a regular file', self.refused(self.second))
                self.assertFalse((self.root/'bin'/'bd.receipt.json').exists())

    def test_p4_the_right_bytes_with_the_wrong_rights_get_755_and_the_receipt(self):
        self.assertIsNone(self.attempt(self.second)[1])
        program, receipt = self.root/'bin'/'bd', self.root/'bin'/'bd.receipt.json'
        for mode, keep in ((0o600, False), (0o777, False), (0o644, True)):
            with self.subTest(mode=oct(mode), receipt=keep):
                program.chmod(mode)
                if not keep:
                    receipt.unlink()
                said, error = self.attempt(self.second)
                self.assertIsNone(error, said)
                self.assertEqual(program.stat().st_mode & 0o7777, 0o755)
                self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')

    def test_p4_a_temporary_name_that_is_a_link_is_not_written_through(self):
        outside = self.base/'outside'
        outside.write_bytes(b'mine')
        (self.root/'bin').mkdir(parents=True)
        for name in ('bd.tmp', '.bd.receipt.json.tmp'):
            (self.root/'bin'/name).symlink_to(outside)
        said, error = self.attempt(self.second)
        self.assertIsNone(error, said)
        self.assertEqual(outside.read_bytes(), b'mine')
        self.assertFalse((self.root/'bin'/'bd').is_symlink())


class DamagedReceipt(BootstrapRig):
    """Round 2, point 7."""

    DAMAGE = (b'{}', b'[]', b'{not json', b'', b'\xff\xfe', b'{"archive_sha256": 1, "binary_sha256": null}')

    def test_7_a_damaged_receipt_of_the_program_at_hand_is_written_again(self):
        self.assertIsNone(self.attempt(self.second)[1])
        whole = self.receipt(self.root)
        for raw in self.DAMAGE:
            with self.subTest(receipt=raw):
                (self.root/'bin'/'bd.receipt.json').write_bytes(raw)
                said, error = self.attempt(self.second)
                self.assertIsNone(error, 'refused: %r' % error)
                self.assertEqual(self.receipt(self.root), whole)

    def test_7_a_damaged_receipt_of_another_program_is_one_sentence(self):
        self.assertIsNone(self.attempt(self.second)[1])
        (self.root/'bin'/'bd').write_bytes(b'#!/bin/sh\necho somebody else\n')
        for raw in self.DAMAGE:
            with self.subTest(receipt=raw):
                (self.root/'bin'/'bd.receipt.json').write_bytes(raw)
                before = tree(self.root)
                self.assertIn('bd.receipt.json is damaged', self.refused(self.second))
                self.assertEqual(tree(self.root), before)


class ThirdRound(BootstrapRig):
    """Round 3: helpers for what is tried, when, and what a refusal leaves; no tests of its own."""

    OLD, NEW = 'bd', '.bd.new'

    def unchanged(self, assets, *said):
        """A replacement that is refused in one sentence, and the runtime (but for the empty lock file) as it was."""
        before = tree(self.root)
        answer = self.refused(assets)
        after = tree(self.root)
        after.pop('office-service.lock', None)
        before.pop('office-service.lock', None)
        self.assertEqual(after, before)
        for words in said:
            self.assertIn(words, answer)
        return answer

    def watched(self, seen, then=None):
        """subprocess.run that adds (program, limit, the service's lock) of every bd that is started to ``seen``, and
        calls ``then(program)`` after it ended."""
        real = subprocess.run

        def run(command, *args, **kwargs):
            name = Path(str(command[0])).name
            if name not in (self.OLD, self.NEW):
                return real(command, *args, **kwargs)
            seen.append((name, kwargs.get('timeout'), self.lock_state()))
            try:
                return real(command, *args, **kwargs)
            finally:
                if then is not None:
                    then(name)
        return mock.patch.object(subprocess, 'run', run)

    def lock_state(self):
        lock = self.root/'office-service.lock'
        if not lock.is_file():
            return 'free'
        fd = os.open(str(lock), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'held'
        finally:
            os.close(fd)
        return 'free'


class SecondLook(ThirdRound):
    """P1: whether bd is replaced is decided by a look and a trial made under the lock of the service."""

    def setUp(self):
        super().setUp()
        self.starts_now = self.base/'starts-now'
        self.pins(release=('#!/bin/sh\n[ -e "%s" ] && exit 0\necho "GLIBC_2.34 not found" >&2\nexit 127\n'
                           % self.starts_now).encode())
        self.first = self.assets(self.base/'release-1', self.release)
        self.second = self.assets(self.base/'release-2', self.static)
        self.assertIsNone(self.attempt(self.first)[1])

    def test_r3p1_the_program_is_tried_again_under_the_lock(self):
        seen = []
        with self.watched(seen):
            said, error = self.attempt(self.second)
        self.assertIsNone(error, said)
        self.assertEqual([(name, lock) for name, _, lock in seen],
                         [('bd', 'free'), ('bd', 'held'), ('.bd.new', 'held')])
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')

    def test_r3p1_a_bd_that_starts_at_the_second_trial_is_kept(self):
        before = tree(self.root)
        with self.watched([], lambda name: self.starts_now.write_text('')):
            said, error = self.attempt(self.second)
        self.assertIsNone(error, said)
        after = tree(self.root)
        after.pop('office-service.lock', None)
        self.assertEqual(after, before, 'a bd that starts was replaced')

    def test_r3p1_a_program_that_was_changed_after_the_first_look_is_not_overwritten(self):
        foreign = b'#!/bin/sh\nexit 3 # somebody else\n'
        with self.watched([], lambda name: (self.root/'bin'/'bd').write_bytes(foreign)):
            said, error = self.attempt(self.second)
        self.assertEqual((self.root/'bin'/'bd').read_bytes(), foreign, 'a foreign program was replaced')
        self.assertIsInstance(error, SystemExit, said)
        self.assertIn('Binary/pin mismatch', str(error))
        self.assertEqual(self.receipt(self.root)['pin'], 'bd')

    def test_r3a1_a_program_that_changes_while_the_new_one_is_tried_is_not_overwritten(self):
        bd, other = self.root/'bin'/'bd', self.base/'other'
        whole = bd.read_bytes()

        def put_another():
            other.write_bytes(b'#!/bin/sh\nexit 0 # it starts\n')
            other.chmod(0o755)
            os.replace(str(other), str(bd))

        def same_size_and_time():
            info = bd.stat()
            bd.write_bytes(whole[:-2] + b'8\n')
            os.utime(str(bd), ns=(info.st_atime_ns, info.st_mtime_ns))

        def put_a_link():
            put_another()
            os.replace(str(bd), str(other))
            bd.symlink_to(other)
        for change in (put_another, same_size_and_time, bd.unlink, put_a_link):
            with self.subTest(change=getattr(change, '__name__', '')):
                if os.path.lexists(str(bd)):
                    bd.unlink()
                bd.write_bytes(whole)
                bd.chmod(0o755)
                left = []

                def then(name):
                    if name == self.NEW:
                        change()
                        left.append(tree(self.root, skip=('bin/.bd.new',)))
                with self.watched([], then):
                    said, error = self.attempt(self.second)
                self.assertEqual(len(left), 1, said)
                self.assertEqual(tree(self.root), left[0], 'what was put there was replaced, or something was left')
                self.assertIsInstance(error, SystemExit, said)
                self.assertRegex(str(error), r'^bd: \S+/bin/bd was changed at this moment: nothing was replaced\. '
                                             r'Prepare again$')

    def test_r3a2_4_a_change_while_the_program_is_read_is_noticed(self):
        import bootstrap
        bd, other, real = self.root/'bin'/'bd', self.base/'other', bootstrap._regular
        whole = bd.read_bytes()
        changed = whole[:-2] + b'8\n'                           # it cannot start either, so it would be replaced

        def in_place():
            bd.write_bytes(changed)

        def another_file():
            other.write_bytes(changed)
            other.chmod(0o755)
            os.replace(str(other), str(bd))
        for change in (in_place, another_file):
            with self.subTest(change=change.__name__):
                bd.write_bytes(whole)
                time.sleep(0.1)                                # a step of the file system's clock, before it changes
                times = []

                class Read:
                    """The open program, which somebody changes directly after its bytes were read."""

                    def __init__(self, stream):
                        self.fileno, self.stream = stream.fileno, stream

                    def read(self):
                        data = self.stream.read()
                        times.append(1)
                        change()
                        return data

                @contextlib.contextmanager
                def regular(name, path, *more):
                    with real(name, path, *more) as stream:
                        second = Path(path).name == self.OLD and stream is not None and self.lock_state() == 'held'
                        yield Read(stream) if second else stream
                with mock.patch.object(bootstrap, '_regular', regular):
                    said, error = self.attempt(self.second)
                self.assertEqual(len(times), 1, 'the second look read the program once')
                self.assertEqual(bd.read_bytes(), changed, 'a program that nobody looked at was replaced')
                self.assertIsInstance(error, SystemExit, said)
                self.assertIn('was changed at this moment: nothing was replaced. Prepare again', str(error))
                self.assertFalse(os.path.lexists(str(self.root/'bin'/self.NEW)))


class EveryTrialEnds(ThirdRound):
    """P2: every start of bd has the limit; no answer ends prepare with 1, one sentence, and no second wait."""

    def setUp(self):
        super().setUp()
        import office_service
        self.office_service = office_service
        self.ctl = self.base/'ctl'
        self.ctl.mkdir()
        self.pins(static=FAKE_BD.replace('@PY@', sys.executable).encode(),
                  dolt=FAKE_DOLT.replace('@PY@', sys.executable).encode())
        self.first = self.assets(self.base/'release-1', self.release)
        self.second = self.assets(self.base/'release-2', self.static)
        env = mock.patch.dict(os.environ, {'FAKE_CTL': str(self.ctl)})
        env.start()
        self.addCleanup(env.stop)

    def prepare(self, assets):
        """office_service.py prepare with these archives: (exit code, stdout, the lines on stderr)."""
        real = self.bootstrap.install

        def install(root, asset_dir=None):
            with self.lock_patch():
                return real(root, asset_dir=assets)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch('office_service.admin.install_binaries', side_effect=install), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.office_service.main(['prepare', '--root', str(self.root), '--db-port', '13399'])
        return code, out.getvalue(), err.getvalue().strip().splitlines()

    def no_answer(self, done, by_bootstrap=False):
        """Only bootstrap.py knows that nothing was replaced, so only its sentence says so."""
        code, _, lines = done
        self.assertEqual(code, 1, done)
        self.assertEqual(len(lines), 1, lines)
        for words in ('bd did not answer', 'run it again when the machine is less busy'):
            self.assertIn(words, lines[0])
        self.assertEqual('nothing was replaced' in lines[0], by_bootstrap, lines[0])
        no_raw_error(self, lines[0])
        return lines[0]

    def finished(self, bd):
        """A finished runtime that carries the release bd with the bytes ``bd``."""
        import shutil
        shutil.rmtree(str(self.root), ignore_errors=True)
        self.pins(release=bd, static=FAKE_BD.replace('@PY@', sys.executable).encode(),
                  dolt=FAKE_DOLT.replace('@PY@', sys.executable).encode())
        self.first = self.assets(self.base/'release-1', self.release)
        self.second = self.assets(self.base/'release-2', self.static)
        self.assertEqual(self.prepare(self.second)[0], 0)
        self.assertFalse((self.root/MARK).exists())
        for path in (self.root/'bin'/'bd', self.root/'bin'/'bd.receipt.json'):
            path.unlink()
        self.assertIsNone(self.attempt(self.first)[1])

    def test_r3p2_every_start_of_bd_has_the_limit(self):
        for state in ('fresh', 'again', 'replaced'):
            with self.subTest(prepare=state):
                if state == 'replaced':
                    self.finished(self.CANNOT)
                seen = []
                with self.watched(seen):
                    done = self.prepare(self.second)
                self.assertEqual(done[0], 0, done)
                self.assertTrue(seen)
                self.assertEqual({limit for _, limit, _ in seen}, {60}, seen)

    def test_r3p2_a_fresh_prepare_whose_bd_does_not_answer_keeps_the_mark_and_the_next_one_finishes(self):
        with self.slow('bd'):
            line = self.no_answer(self.prepare(self.second))
        self.assertIn('60 seconds', line)
        self.assertTrue((self.root/MARK).is_file())
        self.assertEqual(self.prepare(self.second)[0], 0)
        self.assertFalse((self.root/MARK).exists())

    def metrics_off_hangs(self):
        real = subprocess.run

        def run(command, *args, **kwargs):
            if list(command[1:]) == ['metrics', 'off'] and kwargs.get('timeout'):
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return real(command, *args, **kwargs)
        return mock.patch.object(subprocess, 'run', run)

    def test_r3p2_metrics_off_has_an_end_too(self):
        with self.metrics_off_hangs():
            self.no_answer(self.prepare(self.second))
        self.assertTrue((self.root/MARK).is_file())

    def test_r3a5_after_a_replacement_nobody_says_that_nothing_was_replaced(self):
        self.finished(self.CANNOT)
        (self.root/MARK).write_text('unfinished (fixture)\n')
        with self.metrics_off_hangs():
            done = self.prepare(self.second)
        self.assertIn('bd: replaced bd, which cannot start here, by bd_static', done[1])
        self.no_answer(done)

    def test_r3p2_nobody_waits_twice_for_a_bd_that_does_not_answer(self):
        self.finished(self.CANNOT)
        before, tries = tree(self.root), []
        real = subprocess.run

        def run(command, *args, **kwargs):
            if Path(str(command[0])).name == 'bd':
                tries.append(kwargs.get('timeout'))
                if kwargs.get('timeout'):
                    raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return real(command, *args, **kwargs)
        with mock.patch.object(subprocess, 'run', run):
            self.no_answer(self.prepare(self.second), by_bootstrap=True)
        self.assertEqual(tries, [60])
        self.assertEqual(tree(self.root), before)

    def test_r3p2_the_answer_of_a_trial_is_handed_on(self):
        for bd, tries, code in ((self.STARTS + b'# release\n', ['bd'], 0), (self.CANNOT, ['bd', 'bd', '.bd.new'], 0)):
            with self.subTest(bd=bd):
                self.finished(bd)
                seen = []
                with self.watched(seen):
                    done = self.prepare(self.second)
                self.assertEqual(done[0], code, done)
                self.assertEqual([name for name, _, _ in seen], tries)

    def test_r3p2_a_bd_that_cannot_start_and_is_not_replaced_is_said_in_its_own_words(self):
        self.finished(b'#!/bin/sh\necho "GLIBC_2.34 not found (first)" >&2\nexit 127\n')
        fd = held(self.root/'office-service.lock')
        self.addCleanup(os.close, fd)
        seen = []
        with self.watched(seen):
            code, _, lines = self.prepare(self.second)
        self.assertEqual((code, len(lines)), (1, 1), lines)
        self.assertIn('cannot start: GLIBC_2.34 not found (first)', lines[0])
        self.assertEqual([name for name, _, _ in seen], ['bd'], 'it was started once more only to be asked again')

    def test_r3p2_a_real_bd_that_hangs_is_ended_at_the_limit(self):
        self.pins(static=b'#!/bin/sh\nexec sleep 6\n', dolt=FAKE_DOLT.replace('@PY@', sys.executable).encode())
        self.second = self.assets(self.base/'release-2', self.static)
        with mock.patch.object(self.bootstrap, 'START_SECONDS', 1):
            self.assertIn('no answer within 1 seconds', self.no_answer(self.prepare(self.second)))


class TrialThatCannotBeMade(ThirdRound):
    """P4: a trial that could not be made never replaces a bd and leaves no file behind."""

    def setUp(self):
        super().setUp()
        self.assertIsNone(self.attempt(self.first)[1])

    def scratch_fails(self, turn, error):
        """The ``turn``-th scratch folder cannot be made."""
        real, asked = tempfile.mkdtemp, []

        def mkdtemp(*args, **kwargs):
            asked.append(1)
            if len(asked) == turn:
                raise error
            return real(*args, **kwargs)
        return mock.patch.object(tempfile, 'mkdtemp', mkdtemp)

    def test_r3p4_a_scratch_folder_that_cannot_be_made_is_no_answer(self):
        # 1: the first trial, 2: the one under the lock, 3: the new bd. ENOENT is what a machine without any usable
        # temporary folder says; it is no reason to take the bd for one that cannot start.
        for turn in (1, 2, 3):
            for error in (OSError(28, 'No space left on device'), FileNotFoundError(2, 'No usable temporary directory')):
                with self.subTest(turn=turn, error=error.strerror):
                    with self.scratch_fails(turn, error):
                        said = self.unchanged(self.second, 'bd did not answer', 'nothing was replaced', error.strerror)
                    self.assertNotIn('60 seconds', said)

    def test_r3a4_a_scratch_folder_that_goes_away_during_the_trial_is_no_answer(self):
        import shutil
        for bd, tried_last in ((self.STARTS + b'# release\n', 'bd'), (self.CANNOT, '.bd.new')):
            with self.subTest(gone_before=tried_last):
                shutil.rmtree(str(self.root))
                self.pins(release=bd)
                self.assertIsNone(self.attempt(self.assets(self.base/'release-1', self.release))[1])
                second = self.assets(self.base/'release-2', self.static)
                real = subprocess.run

                def run(command, *args, **kwargs):
                    if Path(str(command[0])).name == tried_last:
                        shutil.rmtree(kwargs['cwd'])
                    return real(command, *args, **kwargs)
                with mock.patch.object(subprocess, 'run', run):
                    self.unchanged(second, 'bd did not answer', 'nothing was replaced', 'scratch folder')

    def test_r3a3_2_a_scratch_folder_that_goes_while_bd_runs_is_no_answer_whatever_bd_ends_with(self):
        import shutil
        for code in (0, 1):
            with self.subTest(exit_code=code):
                shutil.rmtree(str(self.root))
                self.pins(release=b'#!/bin/sh\nrm -rf "$HOME"\nexit %d\n' % code)      # its HOME is that folder
                self.assertIsNone(self.attempt(self.assets(self.base/'release-1', self.release))[1])
                self.unchanged(self.assets(self.base/'release-2', self.static), 'bd did not answer',
                               'nothing was replaced', 'its scratch folder was removed while it was tried')

    def test_r3a3_12_with_tmpdir_the_scratch_folder_is_made_there_or_not_at_all(self):
        place, seen, real = self.base/'place', [], subprocess.run

        def run(command, *args, **kwargs):
            seen.append(Path(str(kwargs['cwd'])))
            return real(command, *args, **kwargs)
        with mock.patch.dict(os.environ, {'TMPDIR': str(place)}), mock.patch.object(subprocess, 'run', run):
            self.unchanged(self.second, 'bd did not answer', 'nothing was replaced',
                           'no scratch folder can be made in %s: No such file or directory' % place)
            self.assertEqual(seen, [])
            place.mkdir()
            said, error = self.attempt(self.second)
        self.assertIsNone(error, said)
        self.assertEqual({folder.parent for folder in seen}, {place})
        self.assertEqual(list(place.iterdir()), [])

    def test_r3a4_4_a_relative_tmpdir_in_a_working_folder_that_is_gone_is_no_answer(self):
        gone, here = self.base/'gone', os.getcwd()
        gone.mkdir()
        os.chdir(str(gone))
        try:
            gone.rmdir()
            with mock.patch.dict(os.environ, {'TMPDIR': 'place'}):
                self.unchanged(self.second, 'bd did not answer', 'nothing was replaced',
                               'no scratch folder can be made in place: No such file or directory')
        finally:
            os.chdir(here)

    def test_r3a4_9_with_a_relative_tmpdir_bd_gets_an_absolute_home(self):
        seen, real, here = [], subprocess.run, os.getcwd()

        def run(command, *args, **kwargs):
            seen.append((kwargs['env']['HOME'], str(kwargs['cwd'])))
            return real(command, *args, **kwargs)
        (self.base/'place').mkdir()
        os.chdir(str(self.base))
        try:
            with mock.patch.dict(os.environ, {'TMPDIR': 'place'}), mock.patch.object(subprocess, 'run', run):
                said, error = self.attempt(self.second)
        finally:
            os.chdir(here)
        self.assertIsNone(error, said)
        self.assertTrue(seen)
        for home, folder in seen:
            self.assertEqual((os.path.dirname(home), folder), (os.path.realpath(str(self.base/'place')), home))

    def test_r3a4_9_a_signal_stays_the_reason_when_the_scratch_folder_is_gone_too(self):
        import shutil
        shutil.rmtree(str(self.root))
        self.pins(release=b'#!/bin/sh\nrm -rf "$HOME"\nkill -TERM $$\nsleep 5\n')
        self.assertIsNone(self.attempt(self.assets(self.base/'release-1', self.release))[1])
        said = self.unchanged(self.assets(self.base/'release-2', self.static), 'bd did not answer',
                              'signal 15 ended it before it answered', 'nothing was replaced')
        self.assertNotIn('scratch folder', said)

    def test_r3a4_5_a_name_that_is_too_long_is_a_program_that_cannot_start(self):
        trial = self.bootstrap._starts(self.base/('b'*300))
        self.assertEqual((trial.answer, trial.why),
                         (self.bootstrap.CANNOT, 'it could not be started: ' + os.strerror(36)))

    def test_r3a3_12_without_tmpdir_python_looks_for_the_place(self):
        for value in (None, ''):
            with self.subTest(TMPDIR=value), mock.patch.dict(os.environ), \
                    mock.patch.object(tempfile, 'mkdtemp', side_effect=OSError(28, 'full')) as asked:
                os.environ.pop('TMPDIR', None)
                if value is not None:
                    os.environ['TMPDIR'] = value
                self.bootstrap._starts(self.root/'bin'/'bd')
                self.assertIsNone(asked.call_args.kwargs.get('dir'))

    def test_r3p4_only_the_signals_of_a_program_that_cannot_run_here_mean_cannot_start(self):
        for name in ('XCPU', 'XFSZ', 'ALRM', 'QUIT', 'USR1', 'USR2', 'PIPE', 'TERM', 'KILL', 'HUP', 'INT',
                     'ILL', 'SEGV', 'BUS', 'FPE', 'ABRT', 'SYS'):
            with self.subTest(signal=name):
                import shutil
                shutil.rmtree(str(self.root), ignore_errors=True)
                # No shell script: a run in the background ignores INT and QUIT, and a shell cannot take that back.
                self.pins(release=('#!%s\nimport os, resource, signal, time\n'
                                   'resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n'
                                   'if %r != "KILL":\n    signal.signal(signal.SIG%s, signal.SIG_DFL)\n'
                                   'os.kill(os.getpid(), signal.SIG%s)\ntime.sleep(5)\n'
                                   % (sys.executable, name, name, name)).encode())
                self.assertIsNone(self.attempt(self.assets(self.base/'release-1', self.release))[1])
                second = self.assets(self.base/'release-2', self.static)
                if name in ('ILL', 'SEGV', 'BUS', 'FPE', 'ABRT', 'SYS'):
                    said, error = self.attempt(second)
                    self.assertIsNone(error, said)
                    self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')
                else:
                    self.assertNotIn('60 seconds', self.unchanged(second, 'bd did not answer', 'nothing was replaced'))

    def test_r3p4_a_program_the_system_cannot_execute_is_replaced(self):
        import shutil
        shutil.rmtree(str(self.root))
        self.pins(release=b'\x7fELF, but not one of this machine')
        self.assertIsNone(self.attempt(self.assets(self.base/'release-1', self.release))[1])
        said, error = self.attempt(self.assets(self.base/'release-2', self.static))
        self.assertIsNone(error, said)
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')

    def test_r3p4_a_new_bd_that_cannot_be_put_in_its_place_does_not_stay(self):
        before, real = tree(self.root), os.replace

        def replace(source, target, *args, **kwargs):
            if Path(str(source)).name == '.bd.new':
                raise OSError(28, 'No space left on device', str(target))
            return real(source, target, *args, **kwargs)
        with mock.patch.object(os, 'replace', replace):
            error = self.attempt(self.second)[1]
        self.assertIsInstance(error, OSError)
        after = tree(self.root)
        after.pop('office-service.lock', None)
        self.assertEqual(after, before)

    def test_r3p4_what_a_killed_trial_left_goes_at_the_next_prepare(self):
        left = self.root/'bin'/'.bd.new'
        left.write_bytes(b'half a prog')
        said, error = self.attempt(self.first)
        self.assertIsNone(error, said)
        self.assertFalse(left.exists(), '.bd.new of a killed trial stays')

    def test_r3a3_9_a_link_at_the_name_of_a_trial_goes_wherever_it_points(self):
        folder, file, left = self.base/'elsewhere', self.base/'a-file', self.root/'bin'/'.bd.new'
        folder.mkdir()
        (folder/'kept').write_text('mine')
        file.write_text('mine')
        for target in (folder, file, self.base/'nowhere'):
            with self.subTest(target=target.name):
                if left.is_symlink():
                    left.unlink()
                left.symlink_to(target)
                said, error = self.attempt(self.first)
                self.assertIsNone(error, said)
                self.assertFalse(os.path.lexists(str(left)), 'a link at .bd.new stays')
                self.assertEqual(((folder/'kept').read_text(), file.read_text()), ('mine', 'mine'))

    def test_r3m4_the_other_build_is_for_bd_only(self):
        """dolt knows no --version: with a second pin it would be taken for a program that cannot start."""
        refuses = b'#!/bin/sh\n[ "$1" = version ] || exit 1\n'
        self.pins(dolt=refuses, release=self.STARTS)
        import shutil
        shutil.rmtree(str(self.root))
        first = self.assets(self.base/'release-1', self.release)
        self.assertIsNone(self.attempt(first)[1])
        self.dolt = tar_bytes('bin/dolt', refuses + b'# static\n', mode=0o755)
        self.lock['dolt_static'] = dict(self.lock['dolt'], sha256=sha(self.dolt))
        before = tree(self.root)
        said, error = self.attempt(self.assets(self.base/'release-2', self.release))
        self.assertIsNone(error, said)
        self.assertEqual(tree(self.root), before)
        self.assertIn('dolt: verified existing 2.2.0', said)


def put(path, what, target=None):
    """``what`` in the place of ``path``: a folder, a pipe, a socket or a link to ``target``."""
    if what == 'folder':
        path.mkdir()
    elif what == 'pipe':
        os.mkfifo(str(path))
    elif what == 'socket':
        import socket
        here = os.getcwd()
        os.chdir(str(path.parent))                             # a socket's path is short
        try:
            with socket.socket(socket.AF_UNIX) as made:
                made.bind(path.name)
        finally:
            os.chdir(here)
    else:
        path.symlink_to(target)


class NoMember(BootstrapRig):
    """Addition, point 3: versions.json without a member means the name of the program, as in office_release.py."""

    def test_r3a3_without_a_member_the_name_of_the_program_is_taken(self):
        import shutil
        for state in ('fresh', 'replaced'):
            with self.subTest(runtime=state):
                shutil.rmtree(str(self.root), ignore_errors=True)
                self.pins()
                if state == 'replaced':
                    self.assertIsNone(self.attempt(self.first)[1])
                for key in ('bd', 'bd_static'):
                    del self.lock[key]['member']
                said, error = self.attempt(self.second)
                self.assertIsNone(error, '%r %s' % (error, said))
                self.assertEqual((self.root/'bin'/'bd').read_bytes(), self.STARTS)

    def test_r3a3_an_archive_without_that_name_is_one_sentence(self):
        del self.lock['dolt']['member']                        # its archive has bin/dolt, and no dolt
        self.assertIn('dolt: the archive', self.refused(self.second))

    def test_r3a3_a_member_that_is_no_text_stays_one_sentence(self):
        for member in (12345, 0, False, ['bd'], {}, None, ''):
            with self.subTest(member=member):
                self.lock['bd_static']['member'] = member
                self.assertIn('the member of the archive that versions.json names must be a name that is not empty: '
                              'the release is damaged', self.refused(self.second))


class NothingOutside(ThirdRound):
    """P5 and points 6 to 8: the service's lock, the runtime folder, bin and the temporary names."""

    def ready(self):
        """A new runtime with the bd that cannot start here."""
        import shutil
        shutil.rmtree(str(self.root), ignore_errors=True)
        self.assertIsNone(self.attempt(self.first)[1])

    def test_r3p6_the_lock_of_the_service_must_be_a_regular_file(self):
        self.ready()
        lock, outside = self.root/'office-service.lock', self.base/'outside'
        outside.write_text('mine')
        for what, target, said in (('pipe', None, 'not a regular file'), ('folder', None, 'not a regular file'),
                                   ('socket', None, 'not a regular file'), ('link', outside, 'a symbolic link'),
                                   ('link', self.base/'nowhere', 'a symbolic link')):
            with self.subTest(what=what, target=target):
                put(lock, what, target)
                before = (self.root/'bin'/'bd').read_bytes()
                try:
                    self.assertIn(said, self.refused(self.second))
                    self.assertEqual((self.root/'bin'/'bd').read_bytes(), before)
                    self.assertFalse((self.base/'nowhere').exists())
                finally:
                    lock.rmdir() if what == 'folder' else lock.unlink()
                    self.ready()

    def test_r3p6_the_lock_is_opened_without_waiting(self):
        self.assertIsNone(self.attempt(self.first)[1])
        self.assertIsNone(self.attempt(self.second)[1])        # the lock file is there now
        flags, real = [], os.open

        def opened(path, how, *args, **kwargs):
            flags.append(how)
            return real(path, how, *args, **kwargs)
        with mock.patch.object(os, 'open', opened), self.bootstrap._service_lock(self.root) as free:
            self.assertTrue(free)
        for flag in ('O_NONBLOCK', 'O_NOFOLLOW'):
            self.assertTrue(flags[0] & getattr(os, flag), flag)

    def test_r3p7_a_link_in_the_place_of_the_runtime_is_refused(self):
        for target in (self.base/'elsewhere', self.base/'nowhere'):
            with self.subTest(target=target.name):
                if target.name == 'elsewhere':
                    target.mkdir()
                if self.root.is_symlink():
                    self.root.unlink()
                self.root.symlink_to(target)
                self.assertIn('symbolic link', self.refused(self.second))
                self.assertFalse((self.base/'nowhere').exists())
                self.assertEqual(tree(self.base/'elsewhere'), {})

    def test_r3p7_the_lock_follows_no_link(self):
        (self.base/'elsewhere').mkdir()
        self.root.symlink_to(self.base/'elsewhere')
        entered = False
        try:
            with self.bootstrap.runtime_lock(self.root):
                entered = True
        except SystemExit as error:
            self.assertIn('symbolic link', str(error))
        self.assertFalse(entered)

    def test_r3p7_a_runtime_that_is_moved_while_the_lock_is_taken_is_refused(self):
        real, aside = fcntl.flock, self.base/'aside'
        for new in (True, False):
            with self.subTest(another_folder_in_its_place=new):
                self.root.mkdir(exist_ok=True)

                def flock(fd, how):
                    if self.root.exists() and not aside.exists():
                        os.rename(str(self.root), str(aside))
                        if new:
                            self.root.mkdir()
                    return real(fd, how)
                with mock.patch.object(fcntl, 'flock', flock):
                    self.assertIn('moved or replaced', self.refused(self.second))
                self.assertEqual(tree(aside), {})
                self.assertEqual(tree(self.root), {})
                aside.rmdir()

    def test_r3p5_a_bin_that_is_a_link_is_refused_and_nothing_outside_changes(self):
        outside = self.base/'outside'
        outside.mkdir()
        self.root.mkdir()
        (outside/'bd').write_bytes(self.STARTS)                # the right bytes: it would get its rights and a receipt
        (outside/'bd').chmod(0o600)
        for target in (outside, self.base/'empty', self.base/'nowhere'):
            with self.subTest(target=target.name):
                if target.name == 'empty':
                    target.mkdir()
                if (self.root/'bin').is_symlink():
                    (self.root/'bin').unlink()
                (self.root/'bin').symlink_to(target)
                before = tree(self.base)
                self.assertIn('symbolic link', self.refused(self.second))
                self.assertEqual(tree(self.base), before)

    def test_r3p8_a_bin_that_is_no_folder_is_refused(self):
        self.root.mkdir()
        (self.root/'bin').write_text('mine')
        self.assertIn('not a folder', self.refused(self.second))
        self.assertEqual((self.root/'bin').read_text(), 'mine')

    def test_r3p8_the_mode_is_changed_through_the_open_file(self):
        self.assertIsNone(self.attempt(self.second)[1])
        program, outside = self.root/'bin'/'bd', self.base/'outside'
        outside.write_bytes(b'mine')
        outside.chmod(0o600)
        program.chmod(0o600)
        swapped = []

        def swapping(real):
            def change(path, mode, *args, **kwargs):
                if not swapped:                                # the name leads elsewhere from this moment on
                    swapped.append(1)
                    program.unlink()
                    program.symlink_to(outside)
                return real(path, mode, *args, **kwargs)
            return change
        with mock.patch.object(os, 'chmod', swapping(os.chmod)), mock.patch.object(os, 'fchmod', swapping(os.fchmod)):
            self.attempt(self.second)
        self.assertTrue(swapped)
        self.assertEqual(outside.stat().st_mode & 0o777, 0o600, 'the mode of a file outside the runtime was changed')

    def test_r3p8_a_folder_where_a_temporary_file_belongs_is_refused(self):
        for name in ('bd.tmp', '.bd.receipt.json.tmp', '.bd.new'):
            with self.subTest(name=name):
                import shutil
                shutil.rmtree(str(self.root), ignore_errors=True)
                if name == '.bd.new':
                    self.assertIsNone(self.attempt(self.first)[1])
                (self.root/'bin'/name).mkdir(parents=True)
                before = tree(self.root)
                self.assertIn('%s is a folder' % (self.root/'bin'/name), self.refused(self.second))
                after = tree(self.root)
                after.pop('office-service.lock', None)
                self.assertEqual(after, before)


#: A bd that does as FAKE_BD, and at its first --version after ctl/hold was made says ctl/held and waits for ctl/release.
HOLDING_BD = FAKE_BD.replace("if args[:1] == ['--version']:\n", """if args[:1] == ['--version']:
    import time
    try:
        os.rename(str(ctl / 'hold'), str(ctl / 'held'))
    except OSError:
        pass
    else:
        until = time.time() + 60
        while not (ctl / 'release').exists() and time.time() < until:
            time.sleep(0.02)
""")


@unittest.skipUnless(LINUX, 'prepare and its stand-in programs are Linux only')
class WithoutATestSoFar(SecondLook):
    """Third addition, point 14: changes of the code that every test let through."""

    # Those of SecondLook run in their own class.
    for _name in [name for name in dir(SecondLook) if name.startswith('test')]:
        locals()[_name] = None
    del _name

    def meanwhile(self, change):
        """``change()`` once, when the lock of the service has just been taken: after the first look and trial."""
        real = self.bootstrap._service_lock

        @contextlib.contextmanager
        def locked(root):
            with real(root) as free:
                change()
                yield free
        return mock.patch.object(self.bootstrap, '_service_lock', locked)

    def test_r3a3_14_the_runtime_is_opened_without_following_a_link(self):
        flags, real = [], os.open

        def opened(path, how, *args, **kwargs):
            flags.append((str(path), how))
            return real(path, how, *args, **kwargs)
        with mock.patch.object(os, 'open', opened), self.bootstrap.runtime_lock(self.root):
            pass
        self.assertEqual(flags[0][0], str(self.root))
        self.assertTrue(flags[0][1] & os.O_NOFOLLOW)

    def test_r3a3_14_a_file_that_was_not_written_whole_does_not_stay(self):
        new = self.base/'new'
        with mock.patch.object(os, 'fchmod', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaises(OSError):
            self.bootstrap._write_new(new, b'half a program', 0o755)
        self.assertFalse(new.exists())

    def test_r3a3_14_a_bd_that_is_gone_at_the_second_look_is_said(self):
        with self.meanwhile((self.root/'bin'/'bd').unlink):
            self.assertRegex(self.refused(self.second), r'^bd: \S+/bin/bd was removed at this moment: nothing was '
                                                        r'replaced\. Prepare again$')
        self.assertFalse((self.root/'bin'/'bd').exists())
        self.assertFalse((self.root/'bin'/'.bd.new').exists())

    def test_r3a3_14_the_build_at_hand_does_not_replace_itself(self):
        """Another one put the static build there after the first look; it starts under the temporary name only."""
        self.pins(release=self.CANNOT, static=b'#!/bin/sh\ncase "$0" in *.bd.new) exit 0;; esac\nexit 1\n')
        import shutil
        shutil.rmtree(str(self.root))
        first, second = self.assets(self.base/'release-3', self.release), self.assets(self.base/'release-4', self.static)
        self.assertIsNone(self.attempt(first)[1])
        aside = self.base/'other-runtime'
        self.root, whole = aside, self.root
        self.assertIsNone(self.attempt(second)[1])
        self.root, seen = whole, []

        def static_build():
            for name in ('bd', 'bd.receipt.json'):
                shutil.copy2(str(aside/'bin'/name), str(self.root/'bin'/name))
        with self.meanwhile(static_build), self.watched(seen):
            said = self.attempt(second)[0]
        self.assertEqual([name for name, _, _ in seen], ['bd', 'bd'], said)
        self.assertNotIn('replaced', said)

    def test_r3a3_14_a_folder_at_the_temporary_name_of_the_receipt_is_seen_before_the_replacement(self):
        folder = self.root/'bin'/'.bd.receipt.json.tmp'
        folder.mkdir()
        self.assertIn('%s is a folder' % folder, self.unchanged(self.second))


@unittest.skipUnless(LINUX, 'prepare and its stand-in programs are Linux only')
class TwoPreparesAtOnce(PinnedArchives, unittest.TestCase):
    """Round 2, P2: real processes of office_service.py prepare and bootstrap.py, from a copy of the kit that bundles
    stand-ins of bd and dolt."""

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.kits = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.kits.cleanup)
        cls.kit = Path(cls.kits.name)/'kit'
        cls.kit.mkdir()
        for source in ROOT.glob('*.py'):
            shutil.copyfile(str(source), str(cls.kit/source.name))
        for name in ('VERSION', 'provenance.json'):
            if (ROOT/name).is_file():
                shutil.copyfile(str(ROOT/name), str(cls.kit/name))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.ctl = self.base/'ctl'
        self.ctl.mkdir()
        self.root = self.base/'runtime'
        body = HOLDING_BD.replace('@PY@', sys.executable).encode()
        self.pins(static=body, dolt=FAKE_DOLT.replace('@PY@', sys.executable).encode())
        (self.kit/'versions.json').write_text(json.dumps(self.lock))
        self.env = dict(os.environ, FAKE_CTL=str(self.ctl), HOME=str(self.base), TMPDIR=str(self.base),
                        PYTHONDONTWRITEBYTECODE='1')

    def bundle(self, bd):
        self.assets(self.kit/'vendor', bd)

    def start(self, *command):
        command = command or ('office_service.py', 'prepare', '--root', self.root, '--db-port', '13399')
        return subprocess.Popen([sys.executable, str(self.kit/command[0])] + [str(c) for c in command[1:]],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
                                cwd=str(self.base))

    def end(self, process):
        out, err = process.communicate(timeout=120)
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def ready(self, state):
        """The runtime as the two prepares meet it."""
        if state == 'fresh':
            self.bundle(self.static)
        elif state == 'unfinished':
            self.bundle(self.static)
            (self.ctl/'fail-dolt-user.name').write_text('')
            self.assertEqual(self.end(self.start()).returncode, 1)
            self.assertTrue((self.root/MARK).is_file())
        else:                                                  # the bd that is there cannot start; the release brings one that does
            self.bundle(self.release)
            self.assertEqual(self.end(self.start()).returncode, 1)
            self.bundle(self.static)

    def assert_finished(self):
        self.assertFalse((self.root/MARK).exists())
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')
        self.assertEqual(hashlib.sha256((self.root/'bin'/'bd').read_bytes()).hexdigest(),
                         self.receipt(self.root)['binary_sha256'])
        store = self.root/'dolt-home'/'.dolt'/'config_global.json'
        self.assertEqual(json.loads(store.read_text()), DOLT_SETTINGS)
        self.assertTrue((self.root/'home'/'bd-metrics-off').is_file())
        left = [str(p) for p in self.root.rglob('*') if p.name.endswith(('.tmp', '.new'))]
        self.assertEqual(left, [])

    def wait_held(self, process):
        import time
        until = time.time() + 60
        while not (self.ctl/'held').exists():
            if process.poll() is not None or time.time() > until:
                self.fail('the first prepare never tried bd: %s' % (process.communicate(timeout=60),))
            time.sleep(0.02)

    def second_while_first_waits(self, state, *command):
        self.ready(state)
        (self.ctl/'hold').write_text('')
        first = self.start()
        try:
            self.wait_held(first)
            before = tree(self.root)
            second = self.end(self.start(*command))
            after = tree(self.root)
        finally:
            (self.ctl/'release').write_text('')
            done = self.end(first)
        self.assertEqual(second.returncode, 1, 'the second one ran too: %s' % second.stdout)
        no_raw_error(self, second.stderr)
        self.assertEqual(len(second.stderr.strip().splitlines()), 1, second.stderr)
        self.assertIn('Another prepare is running', second.stderr)
        self.assertEqual(after, before, 'the second one changed something')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_finished()

    def test_p2_a_second_prepare_in_a_fresh_runtime(self):
        self.second_while_first_waits('fresh')

    def test_p2_a_second_prepare_in_an_unfinished_runtime(self):
        self.second_while_first_waits('unfinished')

    def test_p2_a_second_prepare_during_a_replacement(self):
        self.second_while_first_waits('replacement')

    def test_p2_bootstrap_during_a_prepare(self):
        self.second_while_first_waits('fresh', 'bootstrap.py', '--root', self.root)

    def test_p2_several_at_the_same_moment_one_runs_and_the_others_say_so(self):
        import shutil
        for state in ('fresh', 'unfinished', 'replacement'):
            for turn in range(3):
                with self.subTest(state=state, turn=turn):
                    shutil.rmtree(str(self.root), ignore_errors=True)
                    self.ready(state)
                    done = [self.end(process) for process in [self.start() for _ in range(3)]]
                    self.assertIn(0, [one.returncode for one in done], [one.stderr for one in done])
                    for one in done:
                        if one.returncode:
                            self.assertEqual(one.returncode, 1)
                            self.assertEqual(len(one.stderr.strip().splitlines()), 1, one.stderr)
                            self.assertIn('Another prepare is running', one.stderr)
                    self.assert_finished()

    def test_p3_a_service_that_starts_during_a_replacement_is_refused_by_the_lock(self):
        self.ready('replacement')
        # Finished, but for the bd that cannot start: the state in which a service may be started.
        for name in ('data', 'projects', 'backups', 'config', 'dolt-home', 'home'):
            (self.root/name).mkdir(exist_ok=True)
        (self.root/MARK).unlink()
        config = self.base/'office.json'
        config.write_text('{"schema_version":1}')
        (self.ctl/'hold').write_text('')
        first = self.start()
        try:
            self.wait_held(first)
            service = self.end(self.start('office_service.py', 'run', '--root', self.root, '--config', config,
                                          '--logs', self.base/'logs', '--port', '10999', '--stop-seconds', '1'))
        finally:
            (self.ctl/'release').write_text('')
            done = self.end(first)
        self.assertEqual(service.returncode, 1, service.stdout)
        self.assertIn('Office service is already running for this runtime', service.stderr)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.receipt(self.root)['pin'], 'bd_static')

    def test_p6_bootstrap_answers_in_one_sentence(self):
        self.bundle(self.static)
        blocked = self.base/'a-file'
        blocked.write_text('')
        for root in (blocked, blocked/'runtime', self.root):        # the last one: nothing answers at the download address
            with self.subTest(root=root.name):
                line = one_sentence(self, self.end(self.start('bootstrap.py', '--root', root)))
                no_raw_error(self, line)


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
class SlowInTheReleaseTool(ReleaseFixture):
    """Addition, point 2: install, verify, activate and rollback never call a program that did not answer one that
    cannot start."""

    ENDED = b'#!/bin/sh\nkill -TERM $$\nsleep 5\n'

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(ROOT/'tools'))
        self.addCleanup(sys.path.remove, str(ROOT/'tools'))
        import office_release
        self.tool = office_release

    def said(self, run, label='bd'):
        with mock.patch.object(subprocess, 'run', run), self.assertRaises(ValueError) as refused:
            self.tool.starts(label, self.base/'bd', ['--version'], self.scratch)
        return str(refused.exception)

    def test_r3a2_the_lists_are_those_of_bootstrap(self):
        import bootstrap
        for name in ('START_SECONDS', '_CANNOT_ERRORS', '_CANNOT_SIGNALS'):
            self.assertEqual(getattr(self.tool, name, None), getattr(bootstrap, name), name)

    def test_r3a2_three_cases_are_no_answer_and_say_so(self):
        import errno

        def late(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs['timeout'])

        def error(number):
            def run(command, **kwargs):
                raise OSError(number, os.strerror(number), str(command[0]))
            return run

        def ended(number):
            return lambda command, **kwargs: subprocess.CompletedProcess(command, -number, b'')
        no_answer = '%s did not answer (%s): run it again when the machine is less busy'
        for label in ('bd', 'dolt', 'The bundled Python'):
            self.assertEqual(self.said(late, label), no_answer % (label, 'no answer within 60 seconds'))
        for number in (errno.EAGAIN, errno.ENOMEM, errno.ETXTBSY, errno.EMFILE):
            self.assertEqual(self.said(error(number)),
                             no_answer % ('bd', 'it could not be started: ' + os.strerror(number)))
        for number in (1, 2, 9, 15, 24):
            self.assertEqual(self.said(ended(number)), no_answer % ('bd', 'signal %d ended it before it answered' % number))
        for run in [error(number) for number in (errno.ENOEXEC, errno.ENOENT, errno.EACCES)] + \
                [ended(number) for number in (4, 6, 7, 8, 11, 31)]:
            self.assertIn('bd cannot start on this host', self.said(run))

    def test_r3a2_every_command_says_so_and_switches_nothing(self):
        for name in ('admin.py', 'office_service.py', 'http_service.py'):
            (self.repo/name).write_text('pass\n', encoding='utf-8')
        self.commit()
        root = self.base/'installation'

        def install(archive):
            return self.run_tool('install', '--archive', archive, '--sha256', sha(archive.read_bytes()),
                                 '--install-root', root)
        for build in ('build-a', 'build-b'):
            (self.repo/'client.py').write_text('print(%r)\n' % build, encoding='utf-8')
            self.commit()
            self.assertEqual(install(self.build(build)).returncode, 0)
        slow = tar_bytes('bd', self.ENDED, mode=0o755)
        for build in ('build-a', 'build-b'):
            kit = root/'releases'/build/'kit'
            (kit/'vendor'/'bd.tar.gz').write_bytes(slow)
            pins = json.loads((kit/'versions.json').read_text())
            pins['bd']['sha256'] = sha(slow)
            (kit/'versions.json').write_text(json.dumps(pins))
        self.bd_archive.write_bytes(slow)
        self.lock['bd']['sha256'] = sha(slow)
        (self.repo/'versions.json').write_text(json.dumps(self.lock), encoding='utf-8')
        self.commit()
        third = self.build('build-c', '--no-run-check')
        links = [os.readlink(str(root/name)) for name in ('current', 'previous')]
        for action, run in (('install', lambda: install(third)),
                            ('verify', lambda: self.run_tool('verify', '--install-root', root)),
                            ('activate', lambda: self.run_tool('activate', '--install-root', root, '--release', 'build-a')),
                            ('rollback', lambda: self.run_tool('rollback', '--install-root', root))):
            with self.subTest(action=action):
                line = one_sentence(self, run())
                self.assertIn('bd did not answer (signal 15 ended it before it answered): run it again when the '
                              'machine is less busy', line)
                self.assertNotIn('cannot start', line)
                self.assertEqual([os.readlink(str(root/name)) for name in ('current', 'previous')], links)

    def two_releases(self):
        """build-a, then build-b; (the install root, its links)."""
        for name in ('admin.py', 'office_service.py', 'http_service.py'):
            (self.repo/name).write_text('pass\n', encoding='utf-8')
        root = self.base/'installation'
        for build in ('build-a', 'build-b'):
            (self.repo/'client.py').write_text('print(%r)\n' % build, encoding='utf-8')
            self.commit()
            archive = self.build(build)
            done = self.run_tool('install', '--archive', archive, '--sha256', sha(archive.read_bytes()),
                                 '--install-root', root)
            self.assertEqual(done.returncode, 0, done.stderr)
        return root, self.links(root)

    def links(self, root):
        return [os.readlink(str(root/name)) for name in ('current', 'previous')]

    def in_process(self, action, root):
        """(exit code, stdout, stderr) of the tool, run in this process: its limits can be made short."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.tool.main([action, '--install-root', str(root)])
            except SystemExit as stop:
                code = stop.code
            except MemoryError:                                # it says nothing then: the test's to judge
                code = 'MemoryError'
        return code, out.getvalue(), err.getvalue()

    def test_r3a2_3_rollback_with_a_slow_bd_says_only_that_nothing_was_changed(self):
        root, links = self.two_releases()
        kit = root/'releases'/'build-a'/'kit'
        again = 'office-release: Nothing was changed: bd did not answer (%s): run it again when the machine is less busy\n'
        for name, body, want in (
                ('ended', self.ENDED, again % 'signal 15 ended it before it answered'),
                ('hangs', b'#!/bin/sh\nexec sleep 6\n', again % 'no answer within 1 seconds'),
                ('cannot start', b'#!/bin/sh\necho "GLIBC_2.34 not found" >&2\nexit 127\n', None)):
            with self.subTest(bd=name):
                archive = tar_bytes('bd', body, mode=0o755)
                (kit/'vendor'/'bd.tar.gz').write_bytes(archive)
                pins = json.loads((kit/'versions.json').read_text())
                pins['bd']['sha256'] = sha(archive)
                (kit/'versions.json').write_text(json.dumps(pins))
                with mock.patch.object(self.tool, 'START_SECONDS', 1):
                    code, _, said = self.in_process('rollback', root)
                self.assertNotIn(code, (0, None))
                self.assertEqual(self.links(root), links)
                if want:
                    self.assertEqual(said, want)
                    continue
                self.assertEqual(len(said.splitlines()), 1, said)
                self.assertIn('Nothing was changed: the release to go back to, build-a, cannot be used: '
                              'bd cannot start on this host (exit code 127): GLIBC_2.34 not found', said)
                self.assertIn('`activate --release ID` picks another one (installed: build-a, build-b)', said)

    def test_r3a2_3_a_release_whose_python_is_slow_is_not_one_that_cannot_be_used(self):
        import errno
        root, links = self.two_releases()
        real = subprocess.run

        def loading(answer):
            def run(command, *args, **kwargs):
                return answer(command, kwargs) if '-c' in command else real(command, *args, **kwargs)
            return mock.patch.object(subprocess, 'run', run)

        def late(command, kwargs):
            raise subprocess.TimeoutExpired(command, kwargs['timeout'])

        def error(number):
            def answer(command, kwargs):
                raise OSError(number, os.strerror(number))
            return answer

        def ended(code):
            return lambda command, kwargs: subprocess.CompletedProcess(command, code, b'')
        for name, answer, slow, why in (
                ('late', late, True, 'no answer within 120 seconds'),
                ('no process', error(errno.EAGAIN), True, 'it could not be started: ' + os.strerror(errno.EAGAIN)),
                ('no memory', error(errno.ENOMEM), True, 'it could not be started: ' + os.strerror(errno.ENOMEM)),
                ('TERM', ended(-15), True, 'signal 15 ended it before it answered'),
                ('KILL', ended(-9), True, 'signal 9 ended it before it answered'),
                ('SEGV', ended(-11), False, 'it said nothing'),
                ('no program', error(errno.ENOENT), False, os.strerror(errno.ENOENT)),
                ('exit 1', ended(1), False, 'it said nothing')):
            with self.subTest(python=name):
                with loading(answer):
                    code, _, said = self.in_process('rollback', root)
                    checked, _, verify = self.in_process('verify', root)
                self.assertNotIn(code, (0, None))
                self.assertEqual(self.links(root), links)
                self.assertIn('Nothing was changed: ', said)
                self.assertIn('(%s)' % why, said)
                self.assertEqual('cannot be used' in said, not slow, said)
                self.assertEqual('activate --release' in said, not slow, said)
                self.assertEqual((code, checked), (1, 1))
                if slow:
                    wrong = 'its own Python did not answer (%s): run it again when the machine is less busy\n' % why
                    self.assertEqual(said, 'office-release: Nothing was changed: ' + wrong)
                    self.assertEqual(verify, 'office-release: The current release, build-b: ' + wrong)
                else:
                    self.assertEqual(verify, 'office-release: The current release, build-b, cannot be used: its own '
                                             'Python cannot load the service (%s)\n' % why)

    #: What the tool says of a machine without room, after "Nothing was changed: " or the name of the release.
    NO_ROOM = 'it could not be tried, so its programs did not answer (%s): run it again when the machine has room for it\n'

    def without_room(self, root, links, why):
        """rollback and verify say so in these words, and change no link."""
        for action, begins in (('rollback', 'Nothing was changed: '), ('verify', '')):
            code, _, said = self.in_process(action, root)
            self.assertEqual(code, 1, said)
            self.assertEqual(self.links(root), links)
            self.assertEqual(said, 'office-release: ' + begins + self.NO_ROOM % why)

    @staticmethod
    def failing(method, name, error):
        """That method of a Path called ``name`` raises ``error``."""
        real = getattr(Path, method)

        def fails(path, *args, **kwargs):
            if path.name == name and '.git' not in str(path):
                raise error
            return real(path, *args, **kwargs)
        return mock.patch.object(Path, method, fails)

    @staticmethod
    def lock_fails(root, number):
        """The lock of the install root cannot be made or opened."""
        real, lock = os.open, str(root/'.office-release.lock')

        def opened(path, *args, **kwargs):
            if str(path) == lock:
                raise OSError(number, os.strerror(number), lock)
            return real(path, *args, **kwargs)
        return mock.patch.object(os, 'open', opened)

    def test_r3a4_3_without_room_for_the_lock_nothing_was_changed(self):
        import errno
        root, links = self.two_releases()
        lock = root/'.office-release.lock'
        for number, there in ((errno.ENOSPC, False), (errno.EMFILE, True)):
            with self.subTest(error=errno.errorcode[number]):
                if not there:
                    lock.unlink()
                with self.lock_fails(root, number):
                    code, _, said = self.in_process('rollback', root)
                self.assertEqual((code, self.links(root)), (1, links))
                self.assertEqual(said, 'office-release: Nothing was changed: ' + self.NO_ROOM % (
                    'cannot use %s: %s' % (lock, os.strerror(number))))
                lock.touch()

    def test_r3a4_3_without_room_for_the_first_looks_nothing_is_blamed(self):
        import errno
        root, links = self.two_releases()
        why, real = os.strerror(errno.ENOMEM), os.readlink

        def readlink(path, *args, **kwargs):
            if str(path) == str(root/'current'):
                raise OSError(errno.ENOMEM, why)
            return real(path, *args, **kwargs)
        for what, fails in (('root', self.failing('is_dir', root.name, OSError(errno.ENOMEM, why))),
                            ('current', mock.patch.object(os, 'readlink', readlink))):
            for action, begins in (('rollback', 'Nothing was changed: '), ('verify', '')):
                with self.subTest(look=what, action=action):
                    with fails:
                        code, _, said = self.in_process(action, root)
                    self.assertEqual((code, self.links(root)), (1, links))
                    self.assertEqual(said, 'office-release: ' + begins + self.NO_ROOM % why)

    def test_r3a4_3_from_the_first_link_on_nobody_says_that_nothing_was_changed(self):
        import errno
        root, links = self.two_releases()
        for name in ('.current.new', '.previous.new'):         # in this order: the second one after `current` has changed
            for number in (errno.ENOSPC, errno.EMFILE):
                with self.subTest(link=name, error=errno.errorcode[number]):
                    for link, target in zip(('current', 'previous'), links):
                        (root/link).unlink()
                        (root/link).symlink_to(target)
                    with self.failing('symlink_to', name, OSError(number, os.strerror(number), str(root/name))):
                        code, _, said = self.in_process('rollback', root)
                    self.assertEqual((code, said), (1, 'office-release: cannot use %s: %s\n' % (
                        root/name, os.strerror(number))))
                    self.assertEqual(self.links(root), links if name == '.current.new' else [links[1], links[1]])

    def test_r3a4_5_a_python_whose_name_is_too_long_is_a_fault_of_the_release(self):
        root, links = self.two_releases()
        for build in ('build-a', 'build-b'):
            path = root/'releases'/build/'manifest.json'
            path.write_text(json.dumps(dict(json.loads(path.read_text()), python_executable='bin/' + 'p'*300)))
        for action, says in (('verify', 'The current release, build-b, cannot be used: '),
                             ('rollback', 'Nothing was changed: the release to go back to, build-a, cannot be used: ')):
            with self.subTest(action=action):
                code, _, said = self.in_process(action, root)
                self.assertEqual((code, self.links(root)), (1, links))
                self.assertTrue(said.startswith('office-release: ' + says), said)
                self.assertNotIn('did not answer', said)
                self.assertNotIn('run it again', said)

    def test_r3a4_7_a_scratch_folder_that_cannot_be_written_is_no_fault_of_the_release(self):
        import errno
        root, links = self.two_releases()
        for method, name in (('mkdir', 'start-check'), ('write_bytes', 'bd'), ('chmod', 'dolt')):
            for number in (errno.EROFS, errno.EIO, errno.ENOSPC):
                with self.subTest(what=method, error=errno.errorcode[number]), \
                        self.failing(method, name, OSError(number, os.strerror(number), '/tmp/x')):
                    self.without_room(root, links, 'the scratch folder cannot be written: cannot use /tmp/x: '
                                                   + os.strerror(number))

    def test_r3a4_8_an_empty_member_is_no_name(self):
        for member in ('', None, 12345):
            with self.subTest(member=member), self.assertRaises(ValueError) as refused:
                self.tool.vendored({'bd': {'sha256': self.tool.digest(b''), 'member': member}}, 'bd', b'')
            self.assertEqual(str(refused.exception),
                             'versions.json is damaged: the member of bd must be a name that is not empty')

    def test_r3a3_8_no_scratch_folder_is_no_fault_of_the_release(self):
        root, links = self.two_releases()
        real = tempfile.mkdtemp
        for turn in (1, 2):                                    # 1: rollback's look at the programs, verify's at Python
            for error in (OSError(28, 'No space left on device', '/tmp/x'), OSError(122, 'Disk quota exceeded', '/tmp/x'),
                          FileNotFoundError(2, 'No usable temporary directory', '/tmp/x')):
                for action, begins in (('rollback', 'Nothing was changed: '), ('verify', '')):
                    with self.subTest(turn=turn, error=error.strerror, action=action):
                        asked = []

                        def mkdtemp(*args, **kwargs):
                            asked.append(1)
                            if len(asked) == turn:
                                raise error
                            return real(*args, **kwargs)
                        with mock.patch.object(tempfile, 'mkdtemp', mkdtemp):
                            code, _, said = self.in_process(action, root)
                        self.assertEqual((code, self.links(root)), (1, links), said)
                        if (action, turn) == ('verify', 1):
                            begins = 'The current release, build-b: '
                        self.assertEqual(said, 'office-release: ' + begins + self.NO_ROOM % (
                            'no scratch folder can be made: cannot use /tmp/x: ' + error.strerror))

    def test_r3a3_8_a_machine_that_lacks_something_is_no_fault_of_the_release(self):
        import errno
        root, links = self.two_releases()
        for method, name in (('read_text', 'versions.json'), ('read_bytes', 'dolt.tar.gz'),
                             ('read_text', 'manifest.json')):
            for number in (errno.ENOSPC, errno.EDQUOT, errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EAGAIN):
                with self.subTest(what=name, error=errno.errorcode[number]), \
                        self.failing(method, name, OSError(number, os.strerror(number))):
                    self.without_room(root, links, os.strerror(number))
        with self.failing('read_bytes', 'bd.tar.gz', MemoryError()):
            self.without_room(root, links, os.strerror(errno.ENOMEM))
        for number in (errno.ENOENT, errno.EIO, errno.EACCES):              # these stay a fault of the release
            with self.subTest(hard=errno.errorcode[number]), \
                    self.failing('read_text', 'versions.json', OSError(number, os.strerror(number))):
                code, _, said = self.in_process('rollback', root)
                self.assertEqual((code, self.links(root)), (1, links))
                self.assertIn('build-a, cannot be used: Release lacks versions.json', said)
                self.assertIn('activate --release', said)

    def test_r3a3_14_a_path_that_is_no_text_is_refused_as_that(self):
        for raw in (12345, None, ['a'], b'a'):
            with self.subTest(path=raw):
                try:
                    said = str(self.tool._safe_path(raw))
                except Exception as error:                     # noqa: BLE001 - another one is this test's failure
                    said = '%s: %s' % (type(error).__name__, error)
                self.assertTrue(said.startswith('ValueError: Unsafe archive path, no text: '), said)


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
            python.write_text('#!/bin/sh\nif [ "$4" = -c ]; then echo "ModuleNotFoundError: No module named \'admin\'" >&2; '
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

    def with_a_real_python(self, modules):
        """build-a then build-b, whose interpreter is this one, with ``modules`` in both kits."""
        self.python_archive.write_bytes(tar_bytes('bin/python3', ('#!/bin/sh\nexec %s "$@"\n' % sys.executable).encode(),
                                                  mode=0o755))
        for name in modules:
            (self.repo/(name + '.py')).write_text('', encoding='utf-8')
        self.commit()
        return self.two_installed()[0]

    def tool_with_pythonpath(self, folder, *args):
        return subprocess.run([sys.executable, str(ROOT/'tools'/'office_release.py'), *map(str, args)],
                              capture_output=True, text=True,
                              env=dict(os.environ, TMPDIR=str(self.scratch), PYTHONPATH=str(folder)))

    def test_p5_the_modules_of_pythonpath_do_not_count(self):
        """Round 2, point 5: the release lacks two modules, and PYTHONPATH has all three."""
        root = self.with_a_real_python(['admin'])
        elsewhere = self.base/'elsewhere'
        elsewhere.mkdir()
        for name in ('admin', 'office_service', 'http_service'):
            (elsewhere/(name + '.py')).write_text('')
        before = self.links(root)
        line = one_sentence(self, self.tool_with_pythonpath(elsewhere, 'rollback', '--install-root', root))
        self.assertIn('Nothing was changed', line)
        self.assertIn("No module named 'office_service'", line)
        self.assertEqual(self.links(root), before)
        line = one_sentence(self, self.tool_with_pythonpath(elsewhere, 'verify', '--install-root', root))
        self.assertIn("No module named 'office_service'", line)

    def test_p5_a_broken_module_on_pythonpath_spoils_nothing_and_no_byte_code_is_written(self):
        root = self.with_a_real_python(['admin', 'office_service', 'http_service'])
        elsewhere = self.base/'elsewhere'
        elsewhere.mkdir()
        (elsewhere/'json.py').write_text('raise SystemExit("taken from PYTHONPATH")\n')
        (elsewhere/'sitecustomize.py').write_text('raise SystemExit("taken from PYTHONPATH")\n')
        before = tree(root/'releases')
        # The tool itself is started with -I: the release's Python is what is asked here, and gets the same environment.
        env = dict(os.environ, TMPDIR=str(self.scratch), PYTHONPATH=str(elsewhere))
        env.pop('PYTHONDONTWRITEBYTECODE', None)
        for action in ('verify', 'rollback'):
            with self.subTest(action=action):
                done = subprocess.run([sys.executable, '-I', str(ROOT/'tools'/'office_release.py'), action,
                                       '--install-root', str(root)], capture_output=True, text=True, env=env)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(tree(root/'releases'), before, 'something was written into an installed release')

    def test_9_a_damaged_archive_in_the_release_gone_back_to_changes_nothing(self):
        for name, damage in (('bd', lambda data: data[:len(data) // 2]), ('dolt', lambda data: b'no archive at all')):
            with self.subTest(archive=name):
                import shutil
                shutil.rmtree(str(self.base/'installation'), ignore_errors=True)
                shutil.rmtree(str(self.base/'installed-interfaces'), ignore_errors=True)
                for build in ('build-a.tar.gz', 'build-b.tar.gz'):
                    (self.base/build).exists() and (self.base/build).unlink()
                self.repo_reset()
                root = self.two_installed()[0]
                kit = root/'releases'/'build-a'/'kit'
                archive = kit/'vendor'/(name + '.tar.gz')
                archive.write_bytes(damage(archive.read_bytes()))
                pins = json.loads((kit/'versions.json').read_text())
                pins[name]['sha256'] = sha(archive.read_bytes())     # damaged before it was pinned: the digest is right
                (kit/'versions.json').write_text(json.dumps(pins))
                before = self.links(root)
                line = one_sentence(self, self.run_tool('rollback', '--install-root', root))
                self.assertIn('Nothing was changed', line)
                self.assertIn('activate --release', line)
                self.assertEqual(self.links(root), before)

    def test_r3_a_member_that_is_no_text_is_one_sentence(self):
        root = self.two_installed()[0]
        for build, action in (('build-a', 'rollback'), ('build-b', 'verify')):
            pins = root/'releases'/build/'kit'/'versions.json'
            whole = pins.read_text()
            for member in (12345, ['bd'], {}, None, ''):
                with self.subTest(action=action, member=member):
                    lock = json.loads(whole)
                    lock['bd']['member'] = member
                    pins.write_text(json.dumps(lock))
                    before = self.links(root)
                    line = one_sentence(self, self.run_tool(action, '--install-root', root))
                    self.assertIn('versions.json is damaged', line)
                    self.assertEqual(self.links(root), before)
            pins.write_text(whole)

    def test_r3m7_the_lock_of_the_releases_must_be_a_regular_file(self):
        root = self.two_installed()[0]
        lock = root/'.office-release.lock'
        lock.unlink()
        for what in ('pipe', 'folder', 'socket'):
            with self.subTest(what=what):
                put(lock, what)
                before = self.links(root)
                try:
                    line = one_sentence(self, self.run_tool('rollback', '--install-root', root))
                    self.assertIn('not a regular file', line)
                    self.assertEqual(self.links(root), before)
                finally:
                    lock.rmdir() if what == 'folder' else lock.unlink()

    def test_r3m6_the_lock_of_the_releases_is_opened_without_waiting(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('office_release_under_test', str(ROOT/'tools'/'office_release.py'))
        tool = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, 'path', [str(ROOT/'tools')] + sys.path):
            spec.loader.exec_module(tool)
        flags, real = [], os.open

        def opened(path, how, *args, **kwargs):
            flags.append(how)
            return real(path, how, *args, **kwargs)
        with mock.patch.object(os, 'open', opened), tool.release_lock(self.base):
            pass
        for flag in ('O_NONBLOCK', 'O_NOFOLLOW'):
            self.assertTrue(flags[0] & getattr(os, flag), flag)

    def test_9_a_link_in_the_place_of_the_lock_is_not_followed(self):
        root, first, second = self.two_installed()
        lock = root/'.office-release.lock'
        for target in (self.base/'outside', self.base/'outside-new'):
            with self.subTest(target=target.name):
                if target.name == 'outside':
                    target.write_text('mine')
                if lock.is_symlink() or lock.exists():
                    lock.unlink()
                lock.symlink_to(target)
                before = self.links(root)
                line = one_sentence(self, self.run_tool('rollback', '--install-root', root))
                self.assertIn('symbolic link', line)
                self.assertIn('nothing was changed', line)
                self.assertEqual(self.links(root), before)
        self.assertFalse((self.base/'outside-new').exists())

    def test_m3_the_lock_is_exclusive(self):
        """A shared lock elsewhere already stops a switch: LOCK_SH in the tool would let two run at once."""
        root, first, second = self.two_installed()
        fd = os.open(str(root/'.office-release.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        before = self.links(root)
        self.assertIn('Another', one_sentence(self, self.run_tool('rollback', '--install-root', root)))
        self.assertEqual(self.links(root), before)

    @unittest.skipIf(AS_ROOT, 'root may read anything')
    def test_p6_a_record_that_cannot_be_read_is_said_in_words(self):
        root, first, second = self.two_installed()
        record = self.base/'installed-interfaces'/'other.json'
        record.write_text('{}')
        record.chmod(0)
        self.addCleanup(record.chmod, 0o600)
        back = self.run_tool('rollback', '--install-root', root)
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assertIn('record was not updated', back.stdout)
        no_raw_error(self, back.stdout + back.stderr)

    @unittest.skipIf(AS_ROOT, 'root may read anything')
    def test_p6_a_file_that_cannot_be_read_or_written_is_said_in_words(self):
        root, first, second = self.two_installed()
        manifest, before = root/'releases'/'build-a'/'manifest.json', self.links(root)
        manifest.chmod(0)
        for argv in (('rollback', '--install-root', root), ('activate', '--install-root', root, '--release', 'build-a')):
            with self.subTest(action=argv[0], unreadable='manifest.json'):
                self.assertIn('Permission denied', one_sentence(self, self.run_tool(*argv)))
                self.assertEqual(self.links(root), before)
        manifest.chmod(0o644)
        lock = root/'.office-release.lock'
        lock.chmod(0)
        with self.subTest(unreadable=lock.name):
            self.assertIn('Permission denied', one_sentence(self, self.run_tool('rollback', '--install-root', root)))
            self.assertEqual(self.links(root), before)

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

    @unittest.skipIf(AS_ROOT, 'root may write anywhere')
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

    def test_m5_office_verify_refuses_a_runtime_whose_prepare_did_not_finish(self):
        release = self.base/'install'/'releases'/'r1'
        (release/'kit').mkdir(parents=True)
        (release/'manifest.json').write_text(json.dumps({'build_id': 'r1', 'source_commit': 'unknown'}))
        (self.base/'install'/'current').symlink_to('releases/r1')
        root = self.base/'runtime'
        root.mkdir()
        (root/MARK).write_text('unfinished (fixture)\n')
        line = one_sentence(self, self.run_script('tools/office_verify.py', '--install-root', self.base/'install',
                                                  '--root', root, '--port', '10999'))
        self.assertIn('did not finish', line)

    @unittest.skipIf(AS_ROOT, 'root may write anywhere')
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
            # Another process, with its own wait (DEPLOYMENT_LOCK_WAIT_SECONDS, 10 seconds): it gives up and says why.
            result = self.admin('installation-rule', 'on', '--rule', 'independent_approval', '--by', 'orc.sh setup')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('another change to deployment.private.json', result.stderr)
        self.assertIn('still holds its lock', result.stderr)
        self.assertNotIn('independent_approval', self.deployment())


if __name__ == '__main__':
    unittest.main()
