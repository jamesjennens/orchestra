"""kittrial-rzpl, answer 7: the Dolt settings of prepare with the REAL dolt.

prepare asks ``dolt config --global --get KEY`` and adds a setting when the answer is missing: a non-zero exit,
an empty answer or another value. tests/test_office_repeat_rzpl.py checks that with a stand-in dolt; this module
runs the same steps with a real dolt, so the stand-in's answers are checked against the program itself.

Start it as it is: ``python3 -m unittest -v tests.test_office_prepare_real_dolt_rzpl``. It takes the dolt
named in ORCHESTRA_REAL_DOLT, else the one beside the bd that ORCHESTRA_BD_BIN names (CI has it there), else the one
on PATH, and is skipped without one. bd stays a stand-in. Nothing is written outside a temporary folder: HOME and
DOLT_ROOT_PATH are the runtime's own (admin.environment).
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_office_repeat_rzpl import DOLT_SETTINGS, FAKE_BD, MARK  # noqa: E402


def real_dolt():
    named = os.environ.get('ORCHESTRA_REAL_DOLT')
    if named:
        return named
    bd = os.environ.get('ORCHESTRA_BD_BIN')
    if bd:
        beside = Path(bd).expanduser().resolve().with_name('dolt')       # as tests/run_ci.py finds it
        if beside.is_file() and os.access(str(beside), os.X_OK):
            return str(beside)
    return shutil.which('dolt')


DOLT = real_dolt()


@unittest.skipUnless(sys.platform.startswith('linux') and DOLT,
                     'needs a real dolt: name it in ORCHESTRA_REAL_DOLT, have it beside ORCHESTRA_BD_BIN, or put it on PATH')
class RealDoltSettings(unittest.TestCase):
    def setUp(self):
        import office_service
        self.office_service = office_service
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.ctl = self.base/'ctl'
        self.ctl.mkdir()
        self.root = self.base/'runtime'
        env = mock.patch.dict(os.environ, {'FAKE_CTL': str(self.ctl), 'HOME': str(self.base/'login-home'),
                                           'DOLT_DISABLE_EVENT_FLUSH': '1'})
        env.start()
        self.addCleanup(env.stop)

    def install(self, root, asset_dir=None):
        binaries = root/'bin'
        binaries.mkdir(parents=True, exist_ok=True)
        if not (binaries/'dolt').exists():
            shutil.copy2(DOLT, str(binaries/'dolt'))
        if not (binaries/'bd').exists():
            (binaries/'bd').write_text(FAKE_BD.replace('@PY@', sys.executable), encoding='utf-8')
            (binaries/'bd').chmod(0o755)

    def prepare(self):
        with mock.patch('office_service.admin.install_binaries', side_effect=self.install), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                self.office_service.prepare(self.root, 13399)
            except (Exception, SystemExit) as error:          # noqa: BLE001
                return error
        return None

    def get(self, key):
        """What the real dolt answers for KEY in this runtime: (exit code, answer)."""
        import admin
        done = subprocess.run([str(self.root/'bin'/'dolt'), 'config', '--global', '--get', key],
                              env=admin.environment(self.root), capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout.strip()

    def assert_settings(self):
        for key, value in DOLT_SETTINGS.items():
            self.assertEqual(self.get(key), (0, value), key)

    def test_a_prepare_that_stopped_before_the_settings_is_finished_with_them(self):
        (self.ctl/'fail-bd-version').write_text('')
        self.assertIsNotNone(self.prepare())
        self.assertTrue((self.root/MARK).is_file())
        code, _ = self.get('user.name')
        self.assertNotEqual(code, 0, 'the real dolt answers 0 for a key that is not set')
        self.assertIsNone(self.prepare())
        self.assertFalse((self.root/MARK).exists())
        self.assert_settings()

    def test_an_empty_answer_or_another_value_counts_as_missing(self):
        self.assertIsNone(self.prepare())
        self.assert_settings()
        store = self.root/'dolt-home'/'.dolt'/'config_global.json'
        self.assertTrue(store.is_file(), 'the real dolt keeps its global settings elsewhere: %s' % store)
        data = json.loads(store.read_text())
        data['user.name'] = ''
        data['user.email'] = 'someone@else.invalid'
        store.write_text(json.dumps(data))
        self.assertEqual(self.get('user.name')[1], '')
        (self.root/MARK).write_text('office_service.py prepare has not finished in this runtime; run it again.\n')
        self.assertIsNone(self.prepare())
        self.assert_settings()


if __name__ == '__main__':
    unittest.main()
