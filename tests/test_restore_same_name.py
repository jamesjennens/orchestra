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
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import admin  # noqa: E402
import project_creation  # noqa: E402
import web_lifecycle_marks as marks  # noqa: E402
from test_lifecycle_voids import rows as native_rows  # noqa: E402

# CI addendum W-02: restore-new takes POSIX flock locks (the office lock, the backup and restore locks, the
# interface-mutation lock) and the web-state fixtures lock through http_authority. Where fcntl is missing or has
# no non-blocking flock (Windows), those tests cannot run and are skipped with this reason; the clean refusal
# that a host without POSIX locking gets is tested below on every platform (NoPosixLocking).
try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None
POSIX_LOCKS = (os.name == 'posix' and _fcntl is not None and hasattr(_fcntl, 'flock')
               and hasattr(_fcntl, 'LOCK_NB'))
POSIX_LOCKS_REASON = 'restore-new --same-name needs POSIX flock (fcntl with LOCK_NB); this host has none'

NAME = 'alpha'
SERVER_DATABASES = 'Database\ninformation_schema\nmysql\n'
# kittrial-9oyn r2 SN2: a refusal under the locks names the lock files restore-new has written by then.
# kittrial-9oyn r3 item 10: and the interface lock admin.main takes first, when this run created it.
LOCK_FILES = ('office-service.lock', 'backups/alpha.lock', 'backups/alpha.restore.lock')
LOCKS_INTERFACE = (r'Nothing was restored and no project was created; the only file restore-new has written is its '
                   r'empty lock file \.interface-mutations\.lock\.')
LOCKS_OFFICE = (r'Nothing was restored and no project was created; the only files restore-new has written are its '
                r'empty lock files \.interface-mutations\.lock and office-service\.lock\.')
LOCKS_BACKUP = (r'Nothing was restored and no project was created; the only files restore-new has written are its '
                r'empty lock files \.interface-mutations\.lock, office-service\.lock and backups/alpha\.lock\.')
LOCKS_ALL = (r'Nothing was restored and no project was created; the only files restore-new has written are its '
             r'empty lock files \.interface-mutations\.lock, office-service\.lock, backups/alpha\.lock and '
             r'backups/alpha\.restore\.lock\.')


@unittest.skipUnless(POSIX_LOCKS, POSIX_LOCKS_REASON)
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

    def web_service(self):
        import http_auth
        store = http_auth.Store(self.root / 'http-state.json')
        http_auth.Service.bootstrap_superuser(store, 'admin', 'fixture-password')
        service = http_auth.Service(store)
        return service, service.authenticate(service.login('admin', 'fixture-password')['session_token'])

    def web_project(self, project_id, display):
        """Write disposable web state through the two project writers, with no HTTP server."""
        import http_service
        service, principal = self.web_service()
        if project_id is None:
            project_id = service.create_project(principal, display)['id']
            self.assertRegex(project_id, r'^proj_[0-9a-f]{16}$')
        else:
            # Run the registration callback locally. Only the canonical existence probe
            # and the route's HTTP response/audit machinery are outside this fixture.
            handler = SimpleNamespace(service=service, backend=SimpleNamespace(project_exists=lambda pid: True),
                                      _usable=lambda view: view, _mutate=lambda ctx, route, pid, action, **kw: action())
            http_service.ApiHandler._project_register(handler, SimpleNamespace(principal=principal),
                                                      {'project_id': project_id, 'name': display})
        return lambda: service.archive_project(principal, project_id)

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
                self.stderr = err.getvalue()
        return out.getvalue(), err.getvalue(), created


class WebProjectIdentity(SameNameBase):
    def check_project(self, project_id, display, *, archived, refused):
        archive = self.web_project(project_id, display)
        if archived:
            archive()
        (self.backups / 'gamma').mkdir()
        try:
            self.run_restore('--same-name', source='gamma', destination='gamma')
        except ValueError as error:
            self.assertTrue(refused, str(error))
            self.assertIn('project gamma', str(error))
            self.assertIn('archived', str(error))
            self.assertRegex(str(error), LOCKS_INTERFACE + '$')
            if display.lower() != 'gamma':
                self.assertIn(display, str(error))
            self.created.assert_not_called()
        else:
            self.assertFalse(refused, 'archived project gamma was accepted')
            self.created.assert_called_once()

    def test_archived_registration_matches_its_key(self):
        self.check_project('gamma', 'Gamma project', archived=True, refused=True)

    def test_archived_registration_does_not_block_its_display_name(self):
        self.check_project('delta', 'gamma', archived=True, refused=False)

    def test_archived_generated_id_matches_its_display_name(self):
        self.check_project(None, 'Gamma', archived=True, refused=True)

    def test_live_registration(self):
        self.check_project('gamma', 'Gamma project', archived=False, refused=False)

    def test_live_registration_sharing_the_display_name(self):
        self.check_project('delta', 'gamma', archived=False, refused=False)

    def test_live_generated_id(self):
        self.check_project(None, 'Gamma', archived=False, refused=False)

    def test_only_exact_generated_ids_use_the_display_name(self):
        service, principal = self.web_service()
        for pid in ('proj_1', 'proj_0123456789abcdeg', 'proj_0123456789abcdef0', 'proj_0123456789ABCDEF',
                    'PROJ_0123456789abcdef'):
            service.create_project(principal, 'gamma', pid)
            service.archive_project(principal, pid)
        try:
            admin.refuse_same_name_held(self.root, 'gamma')
        except ValueError as error:
            self.fail(str(error))
        service.create_project(principal, 'Other', 'GAMMA')
        service.archive_project(principal, 'GAMMA')
        with self.assertRaisesRegex(ValueError, 'project gamma.*Other'):
            admin.refuse_same_name_held(self.root, 'gamma')


STEPS = ('add-project', 'native restore', 're-point and coordination', admin.MERGE_SLOT_STEP,
         'task files', 'restore marker')
STATES = ('missing', 'uninitialized', 'empty', 'partial')


def slot_states(state, step):
    if step == admin.MERGE_SLOT_STEP and state in ('partial', 'empty'):
        return ('missing', 'damaged', 'healthy', 'unreadable')
    return (None,)


class OrdinaryRestoreNotices(unittest.TestCase):
    def test_text_matches_the_base_for_each_state(self):
        # SHA-256 of the NUL-separated UTF-8 notices from 0298d15c, in the order below.
        expected = {
            'missing': '5d6d2d984246dcab3750744ff58cd425ad858ed36bc4d588f2740d9158c70f17',
            'uninitialized': 'd6c5582fcbdc62b5a27e2d78462e27fba909bb216ab725c120ae5aae9d440249',
            'empty': 'a1415e560cdbab025dad28444286cea754357bfa9bb6566a9dfac7183285e175',
            'partial': '752dd1fe589a13bf48c778bc91b707e680b77d290806e3d6e474c29d50607e53',
        }
        with patch.object(admin, 'missing_operators', return_value=['operator']), \
                patch.object(admin, 'missing_verifiers', return_value=['verifier']):
            authority = admin.recorded_authority_not_compared('ROOT', NAME)
        for state in STATES:
            with self.subTest(state=state):
                notices = [admin.restore_failure_notice(NAME, error, state, step, {'state': slot}, journals, authority)
                           for step in STEPS for slot in slot_states(state, step)
                           for journals in (True, False, None)
                           for error in (RuntimeError(), KeyboardInterrupt(), subprocess.TimeoutExpired('bd', 1))]
                digest = hashlib.sha256('\0'.join(notices).encode('utf-8')).hexdigest()
                self.assertEqual(digest, expected[state])


class SameNameFailureNotices(SameNameBase):
    def assert_recovery(self, text):
        self.assertNotIn('another unused destination name', text)
        self.assertNotIn('NEWNAME', text)
        self.assertNotIn('retire-project', text)
        self.assertNotRegex(text.lower().replace('do not retire the project', ''), r'\bretire\b|can then be retired')
        self.assertIn('Do not retire the project or use this runtime for it again. '
                      'Create a new, empty runtime, put the same backup set in its backups/ with its file '
                      'times (cp -a), and run the same command there. The source backup was not modified.', text)

    def test_recovery_for_every_state_and_step(self):
        facts = {'missing': 'no longer there', 'uninitialized': 'not a working project',
                 'empty': 'an empty, working project', 'partial': 'holds a partial restore'}
        checks = {'missing': 'Run the merge-create', 'damaged': 'Run the merge-create',
                  'healthy': 'Confirm with merge-check', 'unreadable': 'Run merge-check'}

        def fail(*args, **kwargs):
            raise RuntimeError('stopped')

        def finish(root, args, snapshot, current):
            current[0] = step
            args.sidecar_restored = True
            args.journal_restored = False
            fail()

        for step in STEPS:
            for state in STATES:
                for slot in slot_states(state, step):
                    with self.subTest(step=step, state=state, slot=slot), \
                            patch.object(admin, 'write_restore_marker'), \
                            patch.object(admin, 'native_restore', side_effect=fail if step == 'native restore' else None), \
                            patch.object(admin, 'finish_restore', side_effect=finish), \
                            patch.object(admin, 'restore_destination_state', return_value=state), \
                            patch.object(admin, 'project_merge_slot_state', return_value={'state': slot}), \
                            patch.object(admin, 'missing_operators', return_value=['operator']), \
                            patch.object(admin, 'missing_verifiers', return_value=['verifier']):
                        with self.assertRaisesRegex(RuntimeError, 'stopped'):
                            create = fail if step == 'add-project' else lambda *a, **k: None
                            self.run_restore('--same-name', add_project=create)
                        text = self.stderr
                        self.assert_recovery(text)
                        self.assertIn(step, text)
                        if slot:
                            # What mends this runtime comes first, the commands for its operators too.
                            mend, _, _ = text.partition('. If you start over instead: Do not retire')
                            self.assertNotEqual(mend, text)
                            for part in (checks[slot], 'operation journal starts empty', 'NOT re-granted',
                                         'operators add operator', 'verifiers add verifier'):
                                self.assertIn(part, mend)
                            self.assertEqual(text.count('The source backup was not modified.'), 1)
                        else:
                            self.assertIn(facts[state], text)

    def test_ordinary_web_failures_keep_the_original_advice(self):
        @contextlib.contextmanager
        def stopped(root, **options):
            yield
            if shutdown:
                raise RuntimeError('stopped')

        for shutdown, destination in ((True, 'beta'), (False, 'gamma')):
            with self.subTest(shutdown=shutdown), patch.object(admin, 'prepare_http_state_restore'), \
                    patch.object(admin, 'temporary_office_dolt', stopped), \
                    patch.object(admin, 'restore_http_state', side_effect=RuntimeError('stopped')), \
                    self.assertRaisesRegex(RuntimeError, 'stopped'):
                self.run_restore('--restore-http-state', '--credentials', 'keep', destination=destination)
            reason = ('restore-new was stopped while its temporary Dolt was being stopped (stopped): '
                      'the HTTP state was NOT restored. To restore it' if shutdown else
                      'the HTTP state was NOT restored: stopped. To restore the HTTP state')
            self.assertEqual(self.stderr, (
                'The project %s was restored, but %s, run restore-new alpha NEWNAME --restore-http-state '
                '--credentials keep into a NEW name; the clone %s can then be retired (admin.py retire-project '
                '%s --actor OPERATOR --reason REASON, with --force when it holds issues), and its name stays '
                'reserved: a retired name is never reused.\n' % (destination, reason, destination, destination)))

    def test_stopped_while_shutting_down_before_web_restore(self):
        @contextlib.contextmanager
        def stop(*args, **kwargs):
            yield
            raise RuntimeError('stopped')

        with patch.object(admin, 'prepare_http_state_restore'), patch.object(admin, 'temporary_office_dolt', stop), \
                self.assertRaisesRegex(RuntimeError, 'stopped'):
            self.run_restore('--same-name', '--restore-http-state', '--credentials', 'keep')
        self.assertIn('HTTP state was NOT restored', self.stderr)
        self.assert_recovery(self.stderr)

    def test_web_restore_stopped_after_json(self):
        error = RuntimeError('stopped')
        error.http_state_json_restored = 'state.json'
        error.http_state_kept = ['kept.json']
        with patch.object(admin, 'prepare_http_state_restore'), \
                patch.object(admin, 'restore_http_state', side_effect=error), \
                self.assertRaisesRegex(RuntimeError, 'stopped'):
            self.run_restore('--same-name', '--restore-http-state', '--credentials', 'keep')
        self.assertIn('HALF restored', self.stderr)
        self.assertIn('kept.json', self.stderr)
        self.assert_recovery(self.stderr)


class Refusals(SameNameBase):
    """R1-R9: each refusal changes nothing, and add-project is never reached."""

    def projects_now(self):
        return sorted(str(p.relative_to(self.root)) for p in (self.root / 'projects').rglob('*'))

    def everything(self):
        """Every path under the runtime with its bytes (None for a folder), lock files included (T3)."""
        return {str(p.relative_to(self.root)): (None if p.is_dir() else p.read_bytes())
                for p in sorted(self.root.rglob('*'))}

    def assert_refused(self, pattern, *extra, source=NAME, destination=NAME, locks=()):
        """Refused before add-project; nothing changes except, for a refusal under the locks, the empty lock files
        named in ``locks`` (kittrial-9oyn r2, SN2 and T3: the snapshot includes the lock files)."""
        before, projects, every = self.family_bytes(), self.projects_now(), self.everything()
        with self.assertRaisesRegex((ValueError, SystemExit), pattern):
            self.run_restore(*extra, source=source, destination=destination)
        self.created.assert_not_called()
        self.assertEqual(self.family_bytes(), before)
        self.assertFalse((self.root / 'restore-held').exists())
        self.assertEqual(self.projects_now(), projects)
        after = self.everything()
        self.assertEqual({k: v for k, v in after.items() if k in every}, every)
        # .interface-mutations.lock: admin.main takes the deployment-wide interface lock for every restore-new
        # before it reads the arguments (as on the base, 2bf223b4), so every refusal finds it there.
        self.assertEqual({k: v for k, v in after.items() if k not in every},
                         {lock: b'' for lock in ('.interface-mutations.lock',) + tuple(locks) if lock not in every})

    def test_r1_same_name_with_two_different_names(self):
        self.assert_refused(r'^--same-name restores a backup into the project of the same name: give the name twice '
                            r'\(restore-new NAME NAME --same-name\)\. ' + LOCKS_INTERFACE + '$',
                            '--same-name', destination='beta')

    def test_r2_same_name_without_the_flag_keeps_todays_sentence_as_its_prefix(self):
        self.assert_refused(r'^Restore requires a different destination; to restore into the same name in a runtime '
                            r'that does not hold it, add --same-name\.$')

    def test_r3_a_live_project_of_that_name(self):
        (self.root / 'projects' / NAME).mkdir()
        (self.root / 'projects' / NAME / 'something').write_text('x')
        self.assert_refused(r'^restore-new --same-name: project alpha already exists in this runtime\. A same-name '
                            r'restore is only for a runtime that does not hold it\. ' + LOCKS_INTERFACE + '$', '--same-name')

    def test_r3_a_creation_record_of_that_name(self):
        project_creation.write_record(self.root, NAME, {'project': NAME, 'by': 'host', 'state': 'started',
                                                        'stage': 'init', 'started_at': '2026-12-22T00:00:00Z',
                                                        'token': 'ab' * 8})
        self.assert_refused(r'project alpha already exists in this runtime', '--same-name')

    def test_r4_a_retired_name(self):
        retired = self.root / admin.RETIRED_DIR / (NAME + '-20261222T000000Z')
        retired.mkdir(parents=True)
        # kittrial-9oyn r2 T3: the kit's own discovery (retired_entries) finds it; nothing is mocked.
        self.assert_refused(r'^Project name alpha is retired \(retired/alpha-20261222T000000Z\)', '--same-name')

    def test_r5_an_archived_web_project_of_that_name(self):
        archive = self.web_project(None, 'Alpha')
        archive()
        self.assert_refused(r'^restore-new --same-name: the web state of this runtime lists project alpha as '
                            r'archived\. Restore into a runtime that does not hold it\. ' + LOCKS_INTERFACE + '$',
                            '--same-name')

    def test_r5_a_live_web_registration_of_that_name_is_not_a_refusal(self):
        self.web_project(None, NAME)
        self.run_restore('--same-name')
        self.created.assert_called_once()

    def test_r6_a_database_of_that_name_on_the_server(self):
        self.sql.return_value = SERVER_DATABASES + NAME + '\n'
        # kittrial-9oyn r2 SN2: R6 runs under the locks, so it names the lock files instead of "Nothing was changed".
        self.assert_refused(r'^restore-new --same-name: the database server already holds a database for alpha, so a '
                            r'restore would adopt it\. ' + LOCKS_ALL + '$', '--same-name', locks=LOCK_FILES)

    def test_r7_a_running_web_service(self):
        with patch.object(admin, 'http_service_processes', return_value=[4242]):
            self.assert_refused(r'^Refusing restore-new --same-name: an HTTP service is running\. Stop the service '
                                r'first, then run restore-new again\. ' + LOCKS_OFFICE + '$', '--same-name',
                                locks=LOCK_FILES[:1])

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
                                                r'in restore-held/ \(.+\)\. ' + LOCKS_ALL + '$'):
            self.run_restore('--same-name')
        self.created.assert_not_called()
        self.assertEqual(self.family_bytes(), before)
        self.assertEqual((self.root / 'restore-held').read_text(), 'a file where the folder goes')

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


STAMP = '20261222T180000Z'


def frozen_gmtime():
    """time.gmtime() fixed at STAMP for calls without an argument (the held copy's name); others unchanged."""
    import time
    real = time.gmtime
    fixed = time.strptime(STAMP, '%Y%m%dT%H%M%SZ')
    return patch.object(time, 'gmtime', side_effect=lambda *args: real(*args) if args else fixed)


class HeldCopyR2(SameNameBase):
    """kittrial-9oyn r2 SN1 (= 9OYN-01) and T3: the held copy never removes what it did not make."""

    def tree(self, top):
        return {str(p.relative_to(top)): (None if p.is_dir() else p.read_bytes()) for p in sorted(top.rglob('*'))}

    def test_r8_a_held_copy_already_there_survives_byte_for_byte(self):
        earlier = self.root / 'restore-held' / ('alpha-' + STAMP)
        (earlier / 'alpha').mkdir(parents=True)
        (earlier / 'alpha' / 'native.bin').write_bytes(b'an EARLIER generation, kept by the kit')
        (earlier / 'alpha.coordination.json').write_text('{"earlier": true}')
        before = self.tree(earlier)
        source = self.family_bytes()
        error = None
        try:
            with frozen_gmtime():
                out, err, _ = self.run_restore('--same-name')
        except (ValueError, SystemExit) as raised:
            error = raised
        self.assertTrue(earlier.is_dir(), 'the earlier held copy was removed (%s)' % error)
        self.assertEqual(self.tree(earlier), before)
        self.assertIsNone(error)
        held = sorted(p for p in (self.root / 'restore-held').iterdir() if p != earlier)
        self.assertEqual(len(held), 1, held)
        self.assertTrue(held[0].name.startswith('alpha-' + STAMP), held[0].name)
        self.assertEqual({str(p.relative_to(held[0])): p.read_bytes() for p in held[0].rglob('*') if p.is_file()},
                         source)
        self.assertIn(str(held[0]), out + err)

    def test_r8_a_mid_copy_failure_removes_only_the_folders_this_call_made(self):
        import shutil
        real = shutil.copy2

        def fail_on_the_sidecar(src, dst, *args, **kwargs):
            if str(src).endswith('alpha.coordination.json'):
                raise OSError(28, 'No space left on device')
            return real(src, dst, *args, **kwargs)

        with patch.object(shutil, 'copy2', side_effect=fail_on_the_sidecar), \
                self.assertRaisesRegex(ValueError, r'^restore-new --same-name: could not keep a copy of the source '
                                                   r'backup in restore-held/ '):
            self.run_restore('--same-name')
        self.created.assert_not_called()
        # The empty restore-held/ this call made is gone too, not only the partial copy.
        self.assertFalse(os.path.lexists(str(self.root / 'restore-held')))

    def test_r8_a_mid_copy_failure_keeps_an_existing_parent_and_its_copies(self):
        import shutil
        earlier = self.root / 'restore-held' / 'alpha-20200101T000000Z'
        earlier.mkdir(parents=True)
        (earlier / 'kept').write_bytes(b'older')
        real = shutil.copy2

        def fail_on_the_sidecar(src, dst, *args, **kwargs):
            if str(src).endswith('alpha.coordination.json'):
                raise OSError(28, 'No space left on device')
            return real(src, dst, *args, **kwargs)

        with patch.object(shutil, 'copy2', side_effect=fail_on_the_sidecar), \
                self.assertRaisesRegex(ValueError, r'could not keep a copy of the source backup'):
            self.run_restore('--same-name')
        self.assertEqual(sorted(p.name for p in (self.root / 'restore-held').iterdir()), [earlier.name])
        self.assertEqual((earlier / 'kept').read_bytes(), b'older')

    def test_the_held_family_is_the_published_family_only(self):
        published = self.family_bytes()
        (self.backups / ('alpha' + admin.JOURNAL_STORE_NAME + '.staging')).write_bytes(b'a staging snapshot')
        (self.backups / 'alpha.coordination.json.tmp').write_bytes(b'a half-written sidecar')
        self.run_restore('--same-name')
        held = list((self.root / 'restore-held').iterdir())
        self.assertEqual(len(held), 1, held)
        self.assertEqual({str(p.relative_to(held[0])): p.read_bytes() for p in held[0].rglob('*') if p.is_file()},
                         published)


class ArchivedNameUnderTheLockR2(SameNameBase):
    """kittrial-9oyn r2 SN2: the archived-name check runs under the office lock and refuses unusable state."""

    def test_an_archive_written_before_the_lock_is_seen_under_it(self):
        archive = self.web_project('gamma', 'Gamma project')
        (self.backups / 'gamma').mkdir()
        real = admin.office_service_lock

        def lock(root, **options):
            fd = real(root, **options)
            archive()
            return fd

        with patch.object(admin, 'office_service_lock', side_effect=lock), \
                self.assertRaisesRegex(ValueError, r'project gamma.*Gamma project.*' +
                                       LOCKS_BACKUP.replace('alpha', 'gamma') + '$'):
            self.run_restore('--same-name', source='gamma', destination='gamma')
        self.created.assert_not_called()
        self.assertFalse((self.root / 'restore-held').exists())

    def refused_state(self, pattern):
        before = self.family_bytes()
        with self.assertRaisesRegex(ValueError, pattern):
            self.run_restore('--same-name')
        self.created.assert_not_called()
        self.assertEqual(self.family_bytes(), before)
        self.assertFalse((self.root / 'restore-held').exists())

    def test_a_configured_state_path_that_is_missing_refuses(self):
        (self.root / 'deployment.private.json').write_text(json.dumps(
            {'password': 'x', 'unit': 'none', 'port': '3306', 'http_state': str(self.root / 'gone.json')}),
            encoding='utf-8')
        self.refused_state(r'^restore-new --same-name: the web state .*gone\.json.* cannot be read \(.+\), so an '
                           r'archived project of that name cannot be ruled out\. ' + LOCKS_INTERFACE + '$')

    def write_state(self, document):
        (self.root / 'http-state.json').write_text(json.dumps(document), encoding='utf-8')

    def test_a_project_map_that_is_not_a_map_refuses(self):
        self.write_state({'schema_version': 1, 'projects': [{'name': NAME, 'archived': True}]})
        self.refused_state(r'^restore-new --same-name: the web state .* cannot be read \(.+\)')

    def test_a_project_entry_that_is_not_an_object_refuses(self):
        self.write_state({'schema_version': 1, 'projects': {'proj_1': 'alpha'}})
        self.refused_state(r'^restore-new --same-name: the web state .* cannot be read \(.+\)')

    def test_a_project_name_that_is_not_text_refuses(self):
        self.write_state({'schema_version': 1, 'projects': {'proj_1': {'name': ['alpha'], 'archived': True}}})
        self.refused_state(r'^restore-new --same-name: the web state .* cannot be read \(.+\)')

    def test_a_state_that_is_not_an_object_or_has_no_project_map_refuses(self):
        for document in ([], {'schema_version': 1}):
            with self.subTest(document=document):
                self.write_state(document)
                self.refused_state(r'^restore-new --same-name: the web state .* cannot be read \(.+\)')

    def test_an_intentionally_empty_runtime_is_not_a_refusal(self):
        # No configured path and no default file: a fresh take-over runtime.
        self.run_restore('--same-name')
        self.created.assert_called_once()


@unittest.skipUnless(POSIX_LOCKS, POSIX_LOCKS_REASON)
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



class NoPosixLocking(unittest.TestCase):
    """CI addendum W-02: on a host without POSIX locking the office lock restore-new --same-name takes refuses
    cleanly (a ValueError naming the need, "Nothing was changed."), before it creates the lock file. Runs on
    every platform: fcntl is stood in for."""

    def refuse(self, stand_in):
        with tempfile.TemporaryDirectory() as top, patch.dict(sys.modules, {'fcntl': stand_in}):
            with self.assertRaisesRegex(ValueError, r'^restore-new --same-name needs the POSIX runtime lock\. '
                                                    r'Nothing was changed\.$'):
                try:
                    admin.office_service_lock(Path(top), command='restore-new --same-name',
                                              again='run restore-new again')
                except (AttributeError, TypeError) as error:
                    self.fail('no clean refusal: %s: %s' % (type(error).__name__, error))
            self.assertEqual(os.listdir(top), [])

    def test_no_fcntl_refuses_before_the_lock_file(self):
        self.refuse(None)

    def test_an_fcntl_without_non_blocking_flock_refuses_before_the_lock_file(self):
        class Partial:
            LOCK_EX = 2
            LOCK_UN = 8
            def flock(self, fd, op):
                raise AssertionError('a lock without LOCK_NB would wait; it must refuse instead')
        self.refuse(Partial())


class StrictDiscoveryR3(SameNameBase):
    """kittrial-9oyn r3 item 8 (C-R2-08, A-R2-03): in strict mode the default web state is absent only when lstat
    says nothing is there. Anything else at the default path (a FIFO, a folder, a link, dangling or not) is
    refused as a configured path is, before the lock and again under it; an ``archived`` that is not a JSON
    boolean is refused."""

    def default(self):
        return self.root / 'http-state.json'

    def refused(self, pattern=r'^restore-new --same-name: the web state .*http-state\.json.* cannot be read \(.+\), '
                              r'so an archived project of that name cannot be ruled out\. '):
        before = self.family_bytes()
        with self.assertRaisesRegex(ValueError, pattern):
            self.run_restore('--same-name')
        self.created.assert_not_called()
        self.assertEqual(self.family_bytes(), before)
        self.assertFalse((self.root / 'restore-held').exists())

    def test_strict_discovery_returns_whatever_is_at_the_default_path(self):
        target = self.root / 'elsewhere.json'
        makers = {'fifo': lambda path: os.mkfifo(str(path)), 'folder': lambda path: path.mkdir(),
                  'dangling link': lambda path: path.symlink_to(self.root / 'gone.json'),
                  'link to a folder': lambda path: (target.mkdir(), path.symlink_to(target))}
        for what, make in makers.items():
            with self.subTest(what=what):
                make(self.default())
                try:
                    self.assertEqual(admin.resolve_http_state_path(self.root, strict=True),
                                     (self.default(), 'default'))
                finally:
                    if self.default().is_dir() and not self.default().is_symlink():
                        self.default().rmdir()
                    else:
                        self.default().unlink()
                    if target.is_dir():
                        target.rmdir()
        self.assertEqual(admin.resolve_http_state_path(self.root, strict=True), (None, None))

    def test_a_fifo_at_the_default_path_refuses_without_blocking(self):
        os.mkfifo(str(self.default()))
        self.refused()

    def test_a_folder_at_the_default_path_refuses(self):
        self.default().mkdir()
        self.refused()

    def test_a_dangling_link_at_the_default_path_refuses(self):
        self.default().symlink_to(self.root / 'gone.json')
        self.refused()

    def test_a_default_entry_that_appears_before_the_lock_is_refused_under_it(self):
        real = admin.office_service_lock

        def lock(root, **options):
            fd = real(root, **options)
            # After the check before the lock, while this restore holds it: a dangling link at the default path.
            (root / 'http-state.json').symlink_to(root / 'gone.json')
            return fd
        with patch.object(admin, 'office_service_lock', side_effect=lock):
            self.refused(r'^restore-new --same-name: the web state .*http-state\.json.* cannot be read \(.+\), so an '
                         r'archived project of that name cannot be ruled out\. ' + LOCKS_BACKUP + '$')

    def test_an_archived_field_that_is_not_a_json_boolean_refuses(self):
        for value in ('yes', 'true', 1, 0, None, [], {}, 'MISSING'):
            with self.subTest(archived=value):
                project = {'name': NAME} if value == 'MISSING' else {'name': NAME, 'archived': value}
                self.default().write_text(json.dumps({'schema_version': 1, 'projects': {'proj_1': project}}),
                                          encoding='utf-8')
                self.refused()

    def test_an_archived_field_of_another_project_that_is_not_a_boolean_refuses(self):
        self.default().write_text(json.dumps({'schema_version': 1, 'projects': {
            'proj_1': {'name': NAME, 'archived': False}, 'proj_2': {'name': 'beta', 'archived': 'no'}}}),
            encoding='utf-8')
        self.refused()


class FilesNamedR3(SameNameBase):
    """kittrial-9oyn r3 item 10 (C-R2-10, A-R2-04): a refusal names every file restore-new created or kept, the
    interface lock taken first included, and tells a lock file that was already there from one it created. It
    never says "Nothing was changed." when it created a file."""

    def test_same_name_with_the_web_state_flag_names_the_office_lock_it_created(self):
        self.assertFalse((self.root / 'office-service.lock').exists())
        with patch.object(admin, 'http_service_processes', return_value=[4242]), \
                self.assertRaises(ValueError) as raised:
            self.run_restore('--same-name', '--restore-http-state', '--credentials', 'keep')
        self.assertTrue((self.root / 'office-service.lock').exists())
        self.assertNotIn('Nothing was changed', str(raised.exception))
        self.assertTrue(str(raised.exception).endswith(
            'Nothing was restored and no project was created; the only files restore-new has written are its '
            'empty lock files .interface-mutations.lock and office-service.lock.'), str(raised.exception))

    def test_the_web_state_flag_alone_names_the_office_lock_it_created(self):
        (self.backups / 'beta').mkdir()
        with patch.object(admin, 'http_service_processes', return_value=[4242]), \
                self.assertRaises(ValueError) as raised:
            self.run_restore('--restore-http-state', '--credentials', 'keep', destination='beta')
        self.assertTrue((self.root / 'office-service.lock').exists())
        self.assertNotIn('Nothing was changed', str(raised.exception))
        self.assertIn('office-service.lock', str(raised.exception))

    def test_lock_files_that_were_already_there_are_told_apart(self):
        for lock in ('.interface-mutations.lock', 'office-service.lock'):
            (self.root / lock).write_bytes(b'')
        self.sql.return_value = SERVER_DATABASES + NAME + '\n'
        with self.assertRaises(ValueError) as raised:
            self.run_restore('--same-name')
        self.assertTrue(str(raised.exception).endswith(
            'Nothing was restored and no project was created; the only files restore-new has written are its empty '
            'lock files backups/alpha.lock and backups/alpha.restore.lock. The lock files .interface-mutations.lock '
            'and office-service.lock were already there and were left as they were.'), str(raised.exception))
        # Every lock file already there and a refusal before the office lock: nothing was created.
        (self.root / 'projects' / NAME).mkdir()
        (self.root / 'projects' / NAME / 'something').write_text('x')
        with self.assertRaisesRegex(ValueError, r'does not hold it\. Nothing was changed\.$'):
            self.run_restore('--same-name')

    def test_a_held_copy_that_cannot_be_removed_is_named_as_kept(self):
        import shutil
        real = shutil.copy2

        def fail_on_the_sidecar(src, dst, *args, **kwargs):
            if str(src).endswith('alpha.coordination.json'):
                raise OSError(28, 'No space left on device')
            return real(src, dst, *args, **kwargs)

        with patch.object(shutil, 'copy2', side_effect=fail_on_the_sidecar), \
                patch.object(shutil, 'rmtree', return_value=None), frozen_gmtime(), \
                self.assertRaises(ValueError) as raised:
            self.run_restore('--same-name')
        kept = self.root / 'restore-held' / ('alpha-' + STAMP)
        self.assertTrue(kept.is_dir())
        self.assertIn('could not remove restore-held/alpha-%s and restore-held, which it made; they are kept.'
                      % STAMP, str(raised.exception))


if __name__ == '__main__':
    unittest.main()
