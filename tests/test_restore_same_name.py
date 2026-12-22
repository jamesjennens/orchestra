"""restore-new NAME NAME --same-name (kittrial-9oyn): restore a backup into the project of the same name.

A take-over restores every project of a backup copy into a fresh runtime. Without this flag
restore-new refuses SRC == DST (and a different name cuts the project off from its web memberships,
which are keyed by name, and from its web integration marks). These tests cover the refusals, which
all run before anything is written (R1-R9), the mechanism (the source backup family is held aside,
add-project skips its first backup, so backups/NAME is untouched and its lock is not taken twice),
and the web integration marks (kept under the same name only when each one still matches its
restored native event; any other mark is dropped and named).

The real-bd round trip (T7) is in tests/test_restore_same_name_real_bd.py.
"""
import contextlib
import copy
import io
import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import admin  # noqa: E402
import project_creation  # noqa: E402
import web_lifecycle_marks as marks  # noqa: E402
from test_lifecycle_voids import rows as native_rows  # noqa: E402

NAME = 'alpha'
SERVER_DATABASES = 'Database\ninformation_schema\nmysql\n'


class SameNameBase(unittest.TestCase):
    """A runtime holding only the backup family of ``alpha`` (the shape a take-over runtime has)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'projects').mkdir()
        self.backups = self.root / 'backups'
        (self.backups / NAME).mkdir(parents=True)
        (self.backups / NAME / 'native.bin').write_bytes(b'the source generation')
        self.sidecar = {'schema_version': 1, 'status': 'complete',
                        'files': {'.merge-context.json': {'holder': 'alice/session', 'task': 'alpha-1',
                                                          'target': 'main'}}}
        (self.backups / (NAME + '.coordination.json')).write_text(json.dumps(self.sidecar), encoding='utf-8')
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'password': 'x', 'unit': 'none', 'port': '3306'}), encoding='utf-8')
        for name, value in [('backup_lifecycle_void_family', {}), ('restore_lifecycle_void_family', False)]:
            patcher = patch.object(admin, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        sql = patch.object(admin, 'sql', return_value=SERVER_DATABASES)
        self.sql = sql.start()
        self.addCleanup(sql.stop)

    def family_bytes(self):
        found = {}
        for path in sorted(self.backups.rglob('*')):
            if path.is_file() and (path.name == NAME or path.relative_to(self.backups).parts[0].split('.')[0] == NAME) \
                    and not path.name.endswith('.lock'):
                found[str(path.relative_to(self.backups))] = path.read_bytes()
        return found

    def run_restore(self, *extra, source=NAME, destination=NAME, add_project=None, run_bd=None):
        """admin.py restore-new with add_project and bd stood in; returns (stdout, stderr, add_project mock)."""
        argv = ['admin.py', '--root', str(self.root), 'restore-new', source, destination, *extra]

        def made(root, name, **options):
            (root / 'projects' / name).mkdir(parents=True, exist_ok=True)

        create = patch.object(admin, 'add_project', side_effect=add_project or made)
        native = patch.object(admin, 'run_bd', side_effect=run_bd or (lambda root, name, args: 'restored'))
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', argv), patch.object(admin, 'root_path', return_value=self.root), \
                create as created, native, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                admin.main()
            finally:
                self.created = created
        return out.getvalue(), err.getvalue(), created


class Refusals(SameNameBase):
    """R1-R9: each refusal changes nothing, and add-project is never reached."""

    def projects_now(self):
        return sorted(str(p.relative_to(self.root)) for p in (self.root / 'projects').rglob('*'))

    def assert_refused(self, pattern, *extra, source=NAME, destination=NAME):
        before, projects = self.family_bytes(), self.projects_now()
        with self.assertRaisesRegex((ValueError, SystemExit), pattern):
            self.run_restore(*extra, source=source, destination=destination)
        self.created.assert_not_called()
        self.assertEqual(self.family_bytes(), before)
        self.assertFalse((self.root / 'restore-held').exists())
        self.assertEqual(self.projects_now(), projects)

    def test_r1_same_name_with_two_different_names(self):
        self.assert_refused(r'^--same-name restores a backup into the project of the same name: give the name twice '
                            r'\(restore-new NAME NAME --same-name\)\. Nothing was changed\.$',
                            '--same-name', destination='beta')

    def test_r2_same_name_without_the_flag_keeps_todays_sentence_as_its_prefix(self):
        self.assert_refused(r'^Restore requires a different destination; to restore into the same name in a runtime '
                            r'that does not hold it, add --same-name\.$')

    def test_r3_a_live_project_of_that_name(self):
        (self.root / 'projects' / NAME).mkdir()
        (self.root / 'projects' / NAME / 'something').write_text('x')
        self.assert_refused(r'^restore-new --same-name: project alpha already exists in this runtime\. A same-name '
                            r'restore is only for a runtime that does not hold it\. Nothing was changed\.$', '--same-name')

    def test_r3_a_creation_record_of_that_name(self):
        project_creation.write_record(self.root, NAME, {'project': NAME, 'by': 'host', 'state': 'started',
                                                        'stage': 'init', 'started_at': '2026-12-22T00:00:00Z',
                                                        'token': 'ab' * 8})
        self.assert_refused(r'project alpha already exists in this runtime', '--same-name')

    def test_r4_a_retired_name(self):
        retired = self.root / admin.RETIRED_DIR / (NAME + '-20261222T000000Z')
        retired.mkdir(parents=True)
        with patch.object(admin, 'retired_entries', return_value=[(NAME, retired.name)]):
            self.assert_refused(r'^Project name alpha is retired', '--same-name')

    def test_r5_an_archived_web_project_of_that_name(self):
        (self.root / 'http-state.json').write_text(json.dumps(
            {'schema_version': 1, 'projects': {'proj_1': {'name': 'Alpha', 'archived': True}}}), encoding='utf-8')
        self.assert_refused(r'^restore-new --same-name: the web state of this runtime lists project alpha as '
                            r'archived\. Restore into a runtime that does not hold it\. Nothing was changed\.$',
                            '--same-name')

    def test_r5_a_live_web_registration_of_that_name_is_not_a_refusal(self):
        (self.root / 'http-state.json').write_text(json.dumps(
            {'schema_version': 1, 'projects': {'proj_1': {'name': NAME, 'archived': False}}}), encoding='utf-8')
        self.run_restore('--same-name')
        self.created.assert_called_once()

    def test_r6_a_database_of_that_name_on_the_server(self):
        self.sql.return_value = SERVER_DATABASES + NAME + '\n'
        self.assert_refused(r'^restore-new --same-name: the database server already holds a database for alpha, so a '
                            r'restore would adopt it\. Nothing was changed\.$', '--same-name')

    def test_r7_a_running_web_service(self):
        with patch.object(admin, 'http_service_processes', return_value=[4242]):
            self.assert_refused(r'^Refusing restore-new --same-name: an HTTP service is running', '--same-name')

    def test_r7_holds_the_office_lock_even_without_restore_http_state(self):
        import fcntl
        fd = os.open(str(self.root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The lock is held by this process through another open file description: a supervisor's stand-in.
        self.assert_refused(r'^Refusing restore-new --same-name: a web service is running for this runtime',
                            '--same-name')

    def test_r8_the_held_copy_cannot_be_written(self):
        (self.root / 'restore-held').write_text('a file where the folder goes')
        before = self.family_bytes()
        with self.assertRaisesRegex(ValueError, r'^restore-new --same-name: could not keep a copy of the source backup '
                                                r'in restore-held/ \(.+\)\. Nothing was changed\.$'):
            self.run_restore('--same-name')
        self.created.assert_not_called()
        self.assertEqual(self.family_bytes(), before)

    def test_r9_without_coordination_is_refused(self):
        self.assert_refused(r'^--same-name cannot be combined with --without-coordination', '--same-name',
                            '--without-coordination')

    def test_http_state_still_needs_credentials(self):
        self.assert_refused(r'--restore-http-state needs --credentials keep or --credentials revoke',
                            '--same-name', '--restore-http-state')


class Mechanism(SameNameBase):
    def test_held_copy_first_backup_skipped_and_source_untouched(self):
        before = self.family_bytes()
        seen = {}

        def native(root, name, args):
            if args[:2] == ['backup', 'restore']:
                # The native restore reads backups/alpha: it must still be the source generation.
                seen['at-restore'] = self.family_bytes()
            return 'restored'

        out, err, created = self.run_restore('--same-name', run_bd=native)
        created.assert_called_once_with(self.root, NAME, requirements_default=False, first_backup=False)
        self.assertEqual(seen['at-restore'], before)
        held = list((self.root / 'restore-held').iterdir())
        self.assertEqual(len(held), 1, held)
        self.assertRegex(held[0].name, r'^alpha-\d{8}T\d{6}Z$')
        copied = {str(p.relative_to(held[0])): p.read_bytes() for p in held[0].rglob('*') if p.is_file()}
        self.assertEqual(copied, before)
        self.assertEqual(held[0].stat().st_mode & 0o777, 0o700)
        for path in held[0].rglob('*'):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        self.assertIn(str(held[0]), out + err)
        self.assertIn('backups/alpha still holds the source generation', out + err)

    def test_without_the_flag_add_project_is_called_exactly_as_before(self):
        (self.backups / 'beta').mkdir()
        self.run_restore(destination='beta')
        self.created.assert_called_once_with(self.root, 'beta', requirements_default=False)
        self.assertFalse((self.root / 'restore-held').exists())

    def test_initialize_project_without_first_backup_skips_the_target_and_the_backup(self):
        calls = []
        (self.root / 'projects' / NAME).mkdir()
        with patch.object(admin, 'require_creatable_project', return_value=self.root / 'projects' / NAME), \
                patch.object(admin, 'run_bd', side_effect=lambda root, name, args: calls.append(args) or ''), \
                patch.object(admin, 'initialize_requirements_governance'), \
                patch.object(admin, 'provision_merge_slot') as slot, \
                patch.object(admin, 'backup_project') as backup:
            admin.initialize_project(self.root, NAME, first_backup=False)
        backup.assert_not_called()
        slot.assert_called_once()
        self.assertFalse(any(args[:2] == ['backup', 'init'] for args in calls), calls)
        self.assertEqual(calls[0][0], 'init')

    def test_initialize_project_default_still_takes_the_first_backup(self):
        (self.root / 'projects' / NAME).mkdir()
        calls = []
        with patch.object(admin, 'require_creatable_project', return_value=self.root / 'projects' / NAME), \
                patch.object(admin, 'run_bd', side_effect=lambda root, name, args: calls.append(args) or ''), \
                patch.object(admin, 'initialize_requirements_governance'), \
                patch.object(admin, 'provision_merge_slot'), \
                patch.object(admin, 'backup_project') as backup:
            admin.initialize_project(self.root, NAME)
        backup.assert_called_once()
        self.assertTrue(any(args[:2] == ['backup', 'init'] for args in calls), calls)

    def test_add_project_passes_first_backup_false_to_initialize(self):
        seen = {}

        def host_create(root, name, initialize, guards, requirements_default=True):
            seen['initialize'] = initialize

        with patch.object(project_creation, 'host_create', side_effect=host_create), \
                patch.object(admin, 'scheduled_backup_coverage', return_value=(None, '')), \
                patch.object(admin, 'worker_client_setup', return_value=''), \
                contextlib.redirect_stdout(io.StringIO()):
            admin.add_project(self.root, NAME, requirements_default=False, first_backup=False)
        with patch.object(admin, 'initialize_project') as initialize:
            seen['initialize'](self.root, NAME, None)
        initialize.assert_called_once_with(self.root, NAME, None, first_backup=False)

    def test_no_deadlock_on_the_backup_lock(self):
        """T3: with the real flock, a first backup inside the restore would block for ever on backups/alpha.lock."""
        def first_backup_if_any(root, name, **options):
            (root / 'projects' / name).mkdir(parents=True, exist_ok=True)
            if options.get('first_backup', True):
                with admin.backup_lock(root, name):
                    pass

        def alarm(signum, frame):
            raise TimeoutError('restore-new --same-name blocked on its own backup lock')

        previous = signal.signal(signal.SIGALRM, alarm)
        signal.alarm(10)
        try:
            self.run_restore('--same-name', add_project=first_backup_if_any)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        self.created.assert_called_once()


class Marks(unittest.TestCase):
    """T4: web integration marks under --same-name."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = native_rows()
        self.files = self.family_for('pp')
        self.destination = self.root / 'projects' / 'pp'
        self.destination.mkdir(parents=True)

    def family_for(self, project):
        source = self.root / ('source-' + project)
        source.mkdir()
        marks.issue(source, project, self.rows[-1],
                    dict(route=marks.route_for(project, 'p-task'), project=project, capability='coordinate'),
                    enabled=True)
        return marks.backup_files(source, self.rows)

    def restore(self, files, rows, same_name):
        export = '\n'.join(json.dumps(row) for row in rows)
        with patch.object(admin, 'run_bd', return_value=export):
            return admin.restore_web_lifecycle_mark_family(self.root, 'pp', files, same_name=same_name)

    def test_matching_marks_keep_their_binding(self):
        dropped = self.restore(self.files, self.rows, True)
        self.assertEqual(dropped, [])
        journal = marks.read_journal(self.destination)
        self.assertEqual(len(journal['entries']), 1)
        self.assertEqual(journal['invalid'], [])
        self.assertTrue(marks.recorder_eligible(self.rows[-1], 'pp', [], {}, journal))

    def test_a_mark_that_no_longer_matches_its_native_event_is_dropped_and_named(self):
        changed = copy.deepcopy(self.rows)
        changed[-1]['created_by'] = 'another-author'
        dropped = self.restore(self.files, changed, True)
        self.assertEqual(dropped, ['p-task.2'])
        journal = marks.read_journal(self.destination)
        self.assertEqual(journal['entries'], {})
        self.assertEqual(journal['invalid'], [])
        self.assertFalse(marks.recorder_eligible(changed[-1], 'pp', [], {}, journal))

    def test_a_mark_bound_to_another_project_is_dropped(self):
        foreign = self.family_for('qq')
        dropped = self.restore(foreign, self.rows, True)
        self.assertEqual(dropped, ['p-task.2'])
        self.assertEqual(marks.read_journal(self.destination)['entries'], {})

    def test_a_damaged_family_still_refuses(self):
        broken = copy.deepcopy(self.files)
        broken[marks.MANIFEST]['count'] = 5
        with self.assertRaises(ValueError):
            self.restore(broken, self.rows, True)

    def test_without_same_name_a_mismatch_still_refuses_as_today(self):
        changed = copy.deepcopy(self.rows)
        changed[-1]['created_by'] = 'another-author'
        with self.assertRaisesRegex(ValueError, 'native event'):
            self.restore(self.files, changed, False)


class MarkNotice(SameNameBase):
    """T4: what finish_restore prints about the marks, with and without --same-name."""

    def with_marks(self, dropped):
        def family(root, destination, files, same_name=False):
            marks_dir = root / 'projects' / destination / marks.DIRECTORY
            marks_dir.mkdir(parents=True, exist_ok=True)
            (marks_dir / ('a' * 64 + '.json')).write_text('{}')
            return list(dropped) if same_name else None

        journal = {'entries': {'p-task.2': {}}, 'invalid': [], 'present': True, 'bytes': 2}
        return patch.object(admin, 'restore_web_lifecycle_mark_family', side_effect=family), \
            patch.object(marks, 'read_journal', return_value=journal)

    def test_same_name_prints_the_kept_notice(self):
        family, journal = self.with_marks([])
        with family, journal:
            out, err, _ = self.run_restore('--same-name')
        self.assertIn('Restored 1 web integration marks under the same project name; each was checked against its '
                      'restored native event, so they keep their binding.', out + err)
        self.assertNotIn('DO NOT confer', out + err)

    def test_same_name_names_dropped_marks(self):
        family, journal = self.with_marks(['p-task.9'])
        with family, journal:
            out, err, _ = self.run_restore('--same-name')
        self.assertIn('Dropped 1 web integration mark(s)', out + err)
        self.assertIn('p-task.9', out + err)

    def test_a_different_name_keeps_the_old_warning(self):
        (self.backups / 'beta').mkdir()
        family, journal = self.with_marks([])
        with family, journal:
            out, err, _ = self.run_restore(destination='beta')
        self.assertIn('DO NOT confer marked integration eligibility', out + err)
        self.assertNotIn('keep their binding', out + err)


if __name__ == '__main__':
    unittest.main()
