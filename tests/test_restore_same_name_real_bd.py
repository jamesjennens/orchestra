"""kittrial-9oyn T7: restore-new NAME NAME --same-name on a REAL tracker, into a fresh runtime.

Two real-bd runtimes, each with its own scratch Dolt server (the fixture of
tests/test_bd_label_aliases.py, as tests/test_merge_slot_real_bd.py uses it): the SOURCE runtime
holds project ``sn`` with one issue and a complete backup pair; its backup set is copied into the
FRESH runtime's ``backups/`` (what orc.sh take-over does with a shipped copy), and
``restore-new sn sn --same-name`` restores it there under its own name. The restored project is
then checked with the kit's own reads: its rows, its merge slot, and a ``backup sn`` that must
re-point and complete. Nothing here is mocked. Set ORCHESTRA_BD_BIN to the bd binary (a sibling
``dolt`` is needed) or have ``bd`` on PATH; without one the class skips and says so.
"""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import admin  # noqa: E402
import test_bd_label_aliases as rb  # noqa: E402

NAME = 'sn'


def without_inherited_tests(cls):
    for name in dir(rb.RealBdLabelAliasTests):
        if name.startswith('test_') and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


@without_inherited_tests
class _FreshRuntime(rb.RealBdLabelAliasTests):
    """A second runtime with its own Dolt server; used only through its class set-up and tear-down."""


@unittest.skipIf(rb.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rb.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
@without_inherited_tests
class SameNameRealBdTests(rb.RealBdLabelAliasTests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            _FreshRuntime.setUpClass()
        except BaseException:
            super().tearDownClass()
            raise
        cls.fresh = _FreshRuntime.root

    @classmethod
    def tearDownClass(cls):
        try:
            _FreshRuntime.tearDownClass()
        finally:
            super().tearDownClass()

    def bd_at(self, root, *args):
        return subprocess.run([str(root / 'bin' / 'bd'), '--directory', str(root / 'projects' / NAME), '--sandbox',
                               '--actor', 'op', *args], env=admin.environment(root), capture_output=True, text=True,
                              timeout=120)

    def rows(self, root):
        done = self.bd_at(root, 'export', '--all')
        self.assertEqual(done.returncode, 0, done.stderr)
        return sorted((row['id'], row.get('title')) for row in
                      (json.loads(line) for line in done.stdout.splitlines() if line.strip()))

    def admin_main(self, root, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, 'argv', ['admin.py', '--root', str(root), *argv]), \
                mock.patch.object(admin, 'root_path', return_value=root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                admin.main()
                code = 0
            except SystemExit as stop:
                code = stop.code if isinstance(stop.code, int) else 1
            except ValueError as error:
                print(error, file=err)
                code = 1
        return code, out.getvalue(), err.getvalue()

    def test_same_name_restore_into_a_fresh_runtime_on_real_bd(self):
        # The source: a real project with one issue, a merge slot and a complete backup pair.
        with contextlib.redirect_stdout(io.StringIO()):
            admin.add_project(self.root, NAME)
        made = self.bd_at(self.root, 'create', 'same-name fixture issue', '--json')
        self.assertEqual(made.returncode, 0, made.stderr)
        with contextlib.redirect_stdout(io.StringIO()):
            admin.backup_projects(self.root, [NAME])
        source_status = admin.read_backup_status(self.root)
        self.assertEqual(next(item for item in source_status['projects'] if item['name'] == NAME)['status'],
                         'complete', source_status)
        source_rows = self.rows(self.root)
        self.assertIn('same-name fixture issue', [title for _, title in source_rows])

        # The shipped copy: the source's backup set, copied into the fresh runtime's backups/.
        (self.fresh / 'backups').mkdir(exist_ok=True)
        family = sorted(entry for entry in (self.root / 'backups').iterdir()
                        if (entry.name == NAME or entry.name.startswith(NAME + '.'))
                        and not entry.name.endswith('.lock'))
        self.assertIn(NAME + '.coordination.json', [entry.name for entry in family])
        for entry in family:
            target = self.fresh / 'backups' / entry.name
            if entry.is_dir():
                shutil.copytree(str(entry), str(target))
            else:
                shutil.copy2(str(entry), str(target))
        self.assertFalse((self.fresh / 'projects' / NAME).exists())

        # Without the flag: today's refusal, unchanged.
        code, out, err = self.admin_main(self.fresh, 'restore-new', NAME, NAME)
        self.assertNotEqual(code, 0)
        self.assertFalse((self.fresh / 'projects' / NAME).exists())

        code, out, err = self.admin_main(self.fresh, 'restore-new', NAME, NAME, '--same-name')
        self.assertEqual(code, 0, out + err)
        self.assertIn('Restored sn under its own name', out)
        held = list((self.fresh / 'restore-held').iterdir())
        self.assertEqual(len(held), 1, held)

        # The kit's own reads on the restored project.
        self.assertEqual(self.rows(self.fresh), source_rows)
        self.assertEqual(admin.project_merge_slot_state(self.fresh, NAME)['state'], 'healthy')
        # A backup re-points and completes (validate_backup_target runs inside it).
        with contextlib.redirect_stdout(io.StringIO()):
            admin.backup_projects(self.fresh, [NAME])
        status = admin.read_backup_status(self.fresh)
        entry = next(item for item in status['projects'] if item['name'] == NAME)
        self.assertEqual(entry['status'], 'complete', status)
        record = admin.project_backup_record(self.fresh, NAME)
        self.assertEqual(admin.local_backup_path(record['backup_url'], self.fresh / 'projects' / NAME),
                         self.fresh / 'backups' / NAME)

        # A second same-name restore is refused now that the runtime holds the project (R3).
        code, out, err = self.admin_main(self.fresh, 'restore-new', NAME, NAME, '--same-name')
        self.assertNotEqual(code, 0)
        # kittrial-9oyn r2 T3: the refusal sentence itself, not only a nonzero status.
        self.assertIn('restore-new --same-name: project %s already exists in this runtime. A same-name restore is '
                      'only for a runtime that does not hold it. Nothing was changed.' % NAME, out + err)


if __name__ == '__main__':
    unittest.main()
