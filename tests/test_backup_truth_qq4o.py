"""kittrial-qq4o: a backup that tells the truth.

P1  a run in which a part failed (task files, interviews) is incomplete: record, exit code, --require-complete.
P2  a project whose pair is complete is still copied by backup-copy although another part of it failed.
P3  a run older than the limit, or from the future, is not green in health and in --require-complete.
P4  if the second half of the web state cannot be copied, the old pair stays byte for byte.
P5  two halves of the web state from different runs are found by --require-complete.
P6  restore-new says the time and the age of the backup every time, and warns when it lies in the future.
P7  a degraded web state is not complete, and backup-copy does not write it over the one at the destination.
P8  what is on disk counts, not the word of the record: task files without a manifest, recorded files.
P9  a link, a broken link or a folder at the usual place of the web state is degraded, never absent.
P10 a damaged or missing attachment makes its project degraded, and every command says how many.
P11 health gives the reason when the backup is incomplete.
P12 restore-new says that the task files of the backup failed, and does not end with 0.
P13 backup ends with 0, with 3 when only a part beside the pairs failed, and with 1 when a pair or the web state did.
P14 restore-new ends with 4 when a part of the backup failed or could not be placed, with 3 for rights alone.
P15 the nightly unit copies after 0, 1 and 3: a bad project does not keep the healthy ones from being copied.
P16 restore-new from an off-machine copy knows the failed parts of what was copied, from backup-copy-run.json; that
    record speaks only for the pair whose coordination sidecar it names, and a later good copy ends the warning.
P17 a later copy run keeps the entry of each copy that it leaves at the destination, while the sidecar there is the
    one the entry names; and backup-status.json decides after an own backup of the same sidecar that is newer.
P18 an own backup is newer when its entry names the sidecar that is restored and the copy record that stands there,
    whatever the clocks say; one from before the copy was put back is not.
P19 a pair that fails leaves in standing what the last complete entry said of the pair that still stands, over any
    number of nights, for the sidecar it names only; no command takes such an entry for complete.

Everything goes through the commands (admin.py, office_service.health, office_verify) on a scratch runtime;
bd and the native sync are stood in, so no database is needed.
"""
import contextlib
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tools'))
import admin

try:
    import fcntl
    POSIX_LOCKS = hasattr(fcntl, 'LOCK_NB')
except ImportError:
    POSIX_LOCKS = False

HOUR = 3600
JSON_HALF, RECORDS_HALF = admin.HTTP_STATE_JSON, admin.HTTP_STATE_RECORDS


def stamp(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@unittest.skipUnless(POSIX_LOCKS, 'the backup commands need POSIX flock (fcntl with LOCK_NB)')
class Runtime(unittest.TestCase):
    """A scratch runtime with two projects, alpha and beta, and a backup_project that writes a complete pair."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'runtime'
        self.backups = self.root / 'backups'
        self.backups.mkdir(parents=True)
        for name in ('alpha', 'beta'):
            (self.root / 'projects' / name / '.beads').mkdir(parents=True)
            (self.root / 'projects' / name / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

    def pair(self, name):
        (self.backups / name).mkdir(exist_ok=True)
        (self.backups / name / 'native.bin').write_bytes(b'native ' + name.encode())
        (self.backups / (name + '.coordination.json')).write_text(
            json.dumps({'schema_version': 1, 'status': 'complete', 'files': {}}), encoding='utf-8')

    def admin(self, *argv):
        out, err, code = io.StringIO(), io.StringIO(), 0
        with mock.patch.object(sys, 'argv', ['admin.py', '--root', str(self.root)] + list(argv)), \
                mock.patch.object(admin, 'root_path', return_value=self.root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                admin.run_main()
            except SystemExit as stopped:
                code = stopped.code if isinstance(stopped.code, int) else (1 if stopped.code else 0)
                if isinstance(stopped.code, str):
                    err.write(stopped.code)
        return code, out.getvalue(), err.getvalue()

    def backup(self, *argv, task_files=(), interviews=()):
        """``backup ARGV``; the projects named have that part fail, their pair is complete."""
        def project(root, name):
            self.pair(name)
            if name in interviews:
                admin._record_interviews_backup_outcome(error='interview.json is damaged')
            return 'native output for ' + name

        def files(root, name):
            if name in task_files:
                raise OSError('no space left on the disk')
            return {'files': 0, 'bytes': 0, 'records': 0, 'problems': [], 'absent': True}
        with mock.patch.object(admin, 'backup_project', side_effect=project), \
                mock.patch.object(admin, 'backup_task_files', side_effect=files):
            return self.admin('backup', *argv)

    def record(self):
        return json.loads((self.backups / admin.BACKUP_STATUS_NAME).read_text(encoding='utf-8'))

    def write_record(self, **changes):
        """A record written straight to its place, as an older kit or a clock left it (complete pairs beside it)."""
        for name in ('alpha', 'beta'):
            self.pair(name)
        now = stamp(time.time())
        record = {'schema_version': 1, 'scope': 'all', 'generated_at': now, 'status': 'complete',
                  'projects': [{'name': name, 'status': 'complete', 'completed_at': now,
                                'pair': {'native': 'backups/' + name,
                                         'coordination': 'backups/' + name + '.coordination.json'}}
                               for name in ('alpha', 'beta')]}
        record.update(changes)
        (self.backups / admin.BACKUP_STATUS_NAME).write_text(json.dumps(record), encoding='utf-8')
        return record

    def deployment(self, **settings):
        (self.root / 'deployment.private.json').write_text(json.dumps(dict({'password': 'x'}, **settings)),
                                                           encoding='utf-8')

    def health(self):
        import office_service
        with mock.patch.object(office_service, '_database_ready', return_value=True), \
                mock.patch.object(office_service, '_web_probe', return_value=(True, '')):
            return office_service.health(self.root, 1)

    def web_state(self, text='{"schema_version": 1, "day": "first"}', records=True, row='first', folder=None):
        live = (folder or self.root) / JSON_HALF
        live.parent.mkdir(exist_ok=True)
        live.write_text(text, encoding='utf-8')
        beside = Path(str(live) + '.records.sqlite3')
        if beside.exists():
            beside.unlink()
        if records:
            base = sqlite3.connect(str(beside))
            try:
                base.execute('CREATE TABLE rows (value TEXT)')
                base.execute('INSERT INTO rows VALUES (?)', (row,))
                base.commit()
            finally:
                base.close()
        return live

    def halves(self):
        return {name: (self.backups / name).read_bytes() for name in (JSON_HALF, RECORDS_HALF)
                if (self.backups / name).is_file()}

    def assert_no_temporaries(self):
        self.assertEqual([], [path.name for path in self.backups.iterdir() if path.name.startswith('.http-state')])


class FailedPart(Runtime):
    """P1 and ruling 1."""

    def assert_incomplete(self, outcome, project, *parts):
        code, out, err = outcome
        self.assertEqual(3, code, out + err)
        last = err.rstrip('\n').splitlines()[-1]
        self.assertIn(project, last)
        for part in parts:
            self.assertIn(part, last)
        record = self.record()
        self.assertEqual('incomplete', record['status'])
        entry = next(item for item in record['projects'] if item['name'] == project)
        self.assertEqual('complete', entry['status'], 'the state of the pair is what it was')
        code, _, err = self.admin('backup-status', '--require-complete')
        self.assertNotEqual(0, code)
        self.assertIn(project, err)
        for part in parts:
            self.assertIn(part, err)
        self.assertNotIn('beta', err.splitlines()[-1], 'a project with every part is not named')

    def test_failed_task_files_make_the_run_incomplete(self):
        outcome = self.backup('--all', task_files=['alpha'])
        self.assert_incomplete(outcome, 'alpha', 'task files')
        self.assertNotIn('is complete.', outcome[1])
        self.assertIn('is incomplete.', outcome[1])

    def test_failed_interviews_make_the_run_incomplete(self):
        self.assert_incomplete(self.backup('--all', interviews=['alpha']), 'alpha', 'interviews')

    def test_both_parts_of_one_project_are_named(self):
        self.assert_incomplete(self.backup('--all', task_files=['alpha'], interviews=['alpha']),
                               'alpha', 'task files', 'interviews')

    def test_one_project_by_name_exits_non_zero_too(self):
        code, out, err = self.backup('alpha', task_files=['alpha'])
        self.assertEqual(3, code, out + err)
        self.assertIn('alpha', err.splitlines()[-1])
        self.assertIn('task files', err.splitlines()[-1])

    def test_a_clean_run_is_complete_as_before(self):
        code, out, err = self.backup('--all')
        self.assertEqual(0, code, err)
        self.assertEqual('complete', self.record()['status'])
        self.assertEqual(0, self.admin('backup-status', '--require-complete')[0])

    def test_a_failed_pair_wins_over_a_failed_part(self):
        def project(root, name):
            self.pair(name)
            if name == 'beta':
                raise RuntimeError('the sync was refused')
            admin._record_interviews_backup_outcome(error='interview.json is damaged')
            return 'native'
        with mock.patch.object(admin, 'backup_project', side_effect=project):
            code, _, err = self.admin('backup', '--all')
        self.assertEqual(1, code)
        self.assertRegex(err.splitlines()[-1], r'^backup incomplete for: beta alpha \(interviews\) ')
        self.assertEqual(['complete', 'failed'], [entry['status'] for entry in self.record()['projects']])

    def test_a_degraded_web_state_wins_over_a_failed_part(self):
        self.web_state(records=False)
        code, _, err = self.backup('--all', task_files=['alpha'])
        self.assertEqual(1, code)
        self.assertRegex(err.splitlines()[-1], r'alpha \(task files\) the HTTP state')

    def test_a_failed_part_carried_forward_keeps_the_record_incomplete(self):
        self.backup('--all', task_files=['alpha'])
        code, out, err = self.backup('beta')
        self.assertEqual(0, code, err)
        self.assertEqual('incomplete', self.record()['status'])

    def test_health_is_not_green_after_a_failed_part(self):
        self.backup('--all', interviews=['alpha'])
        line, code = self.health()
        self.assertIn(' backup=incomplete ', line)
        self.assertRegex(line, r'reason=backup: alpha: .*interviews.*damaged')
        self.assertEqual(1, code)

    def test_health_gives_the_reason_of_a_project_that_failed(self):
        def project(root, name):
            self.pair(name)
            if name == 'beta':
                raise RuntimeError('the sync was refused')
            return 'native'
        with mock.patch.object(admin, 'backup_project', side_effect=project):
            self.admin('backup', '--all')
        line, code = self.health()
        self.assertEqual(1, code)
        self.assertRegex(line, r'backup=incomplete .*reason=backup: beta: .*the sync was refused')
        with mock.patch.object(admin, 'backup_project', side_effect=project):
            self.admin('backup', 'beta')
        self.assertRegex(self.health()[0], r'reason=backup: beta: ', 'a project comes before the scope of the run')
        self.write_record(scope='named')
        self.assertRegex(self.health()[0], r'backup=incomplete .*reason=backup: the last run was a named run')
        self.assertLess(len(self.health()[0]), 400)

    def test_a_record_of_an_older_kit_is_read_and_its_failed_part_reported(self):
        record = self.write_record()
        record['projects'][0]['task_files'] = {'status': 'failed', 'reason': 'no space left'}
        self.write_record(projects=record['projects'])                     # status: complete, as the older kit wrote
        self.assertEqual(0, self.admin('backup-status')[0], 'the record can still be read')
        code, _, err = self.admin('backup-status', '--require-complete')
        self.assertNotEqual(0, code)
        self.assertIn('alpha', err)
        self.assertIn('task files', err)
        self.assertIn('no space left', err)
        line, code = self.health()
        self.assertIn(' backup=incomplete ', line)
        self.assertEqual(1, code)

    def test_this_kit_does_not_write_complete_beside_a_failed_part(self):
        record = self.write_record()
        record['projects'][0]['interviews'] = {'status': 'failed', 'reason': 'damaged'}
        with self.assertRaisesRegex(ValueError, 'must be incomplete'):
            admin.write_backup_status(self.root, record)


class DamagedAttachments(Runtime):
    """P10 and ruling 11, which replaces ruling 2."""

    def setUp(self):
        super().setUp()
        import task_files
        project = self.root / 'projects' / 'alpha'
        self.blobs = []
        for content in (b'good', b'to be damaged', b'to be lost'):
            digest, size, _ = task_files.receive(io.BytesIO(content).read, len(content), project)
            task_files._write_entry(project, {
                'schema_version': 1, 'task': 't1', 'sha256': digest, 'name': 'a.bin', 'bytes': size,
                'media_type': task_files.OPAQUE, 'direction': 'to-worker', 'note': None, 'by': 'coord',
                'at': '2026-10-22T08:00:00Z', 'record_comment': 'c1', 'withdrawn': None})
            stored = task_files.blob_path(project, digest)
            self.blobs.append(stored)
        self.blobs[1].write_bytes(b'TO BE DAMAGED')
        self.blobs[2].unlink()

    def run_all(self, *argv):
        with mock.patch.object(admin, 'backup_project', side_effect=lambda root, name: self.pair(name) or 'native'):
            return self.admin('backup', *(argv or ['--all']))

    def test_the_project_is_degraded_and_the_run_complete(self):
        code, out, err = self.run_all()
        self.assertEqual(0, code, err)
        self.assertEqual('complete', self.record()['status'])
        self.assertIn('2 task files', self.record()['projects'][0].get('degraded', ''))
        summary = next(line for line in out.splitlines() if line.startswith('Backed up'))
        self.assertRegex(summary, r'1 degraded \(alpha: 2 task files')
        self.assertIn('is complete.', summary)
        self.web_state()
        code, out, err = self.run_all('alpha')
        self.assertEqual(0, code, err)
        self.assertRegex(out.splitlines()[-1], r'alpha.*2 task files')

    def test_backup_status_names_them_and_require_clean_refuses(self):
        self.run_all()
        for argv in (['backup-status'], ['backup-status', '--require-complete']):
            code, out, err = self.admin(*argv)
            self.assertEqual(0, code, err)
            json.loads(out)                                                # stdout stays one JSON document
            self.assertRegex(err, r'alpha: 2 task files')
        code, _, err = self.admin('backup-status', '--require-clean')
        self.assertNotEqual(0, code)
        self.assertIn('alpha', err.splitlines()[-1])
        target = Path(self.temp.name) / 'copy'
        self.assertNotEqual(0, self.admin('backup-copy', str(target), '--require-clean')[0])
        code, _, err = self.admin('backup-copy', str(target))
        self.assertEqual(0, code, err)

    def test_a_record_of_an_older_kit_that_only_counted_them(self):
        record = self.write_record()
        record['projects'][0]['task_files'] = {'status': 'complete', 'files': 1, 'bytes': 4, 'problems': 2,
                                               'path': 'backups/alpha.task-files'}
        self.write_record(projects=record['projects'])
        self.assertRegex(self.admin('backup-status')[2], r'alpha: 2 task files')
        self.assertNotEqual(0, self.admin('backup-status', '--require-clean')[0])

    def test_health_stays_complete_and_says_the_number(self):
        self.run_all()
        line, code = self.health()
        self.assertEqual(0, code)
        self.assertIn(' backup=complete ', line)
        self.assertRegex(line, r'alpha: 2 task files')

    def test_a_restore_says_it(self):
        self.run_all()
        self.assertRegex(admin.restore_degraded_note(self.root, 'alpha', 'fresh') or '', r'2 task files')


class CopyWithAFailedPart(Runtime):
    """P2."""

    def test_the_complete_pair_is_copied_and_the_part_named(self):
        self.backup('--all', task_files=['alpha'], interviews=['beta'])
        target = Path(self.temp.name) / 'off-machine'
        code, out, err = self.admin('backup-copy', str(target))
        self.assertEqual(0, code, err)
        for name in ('alpha', 'beta'):
            self.assertEqual(b'native ' + name.encode(), (target / name / 'native.bin').read_bytes())
            self.assertTrue((target / (name + '.coordination.json')).is_file())
        run = json.loads((target / admin.BACKUP_COPY_RUN_NAME).read_text(encoding='utf-8'))
        self.assertEqual([], run['skipped'])
        self.assertEqual('incomplete', json.loads((target / admin.BACKUP_STATUS_NAME).read_text(encoding='utf-8'))['status'])
        self.assertRegex(out, r'alpha.*task files')
        self.assertRegex(out, r'beta.*interviews')

    def test_all_or_nothing_refuses_and_names_the_part(self):
        self.backup('--all', task_files=['alpha'])
        target = Path(self.temp.name) / 'off-machine'
        code, _, err = self.admin('backup-copy', str(target), '--all-or-nothing')
        self.assertNotEqual(0, code)
        self.assertRegex(err, r'alpha.*task files')
        self.assertFalse((target / 'alpha').exists())


class Age(Runtime):
    """P3 and ruling 3."""

    def at(self, seconds_ago):
        return self.write_record(generated_at=stamp(time.time() - seconds_ago))

    def assert_wrong(self, words, *argv):
        code, _, err = self.admin('backup-status', '--require-complete', *argv)
        self.assertNotEqual(0, code)
        self.assertIn(words, err)
        self.assertNotIn('not every project', err, 'the pairs are complete, and nothing says otherwise')

    def assert_right(self, *argv):
        code, _, err = self.admin('backup-status', '--require-complete', *argv)
        self.assertEqual(0, code, err)

    def test_the_default_limit_is_26_hours(self):
        self.at(26 * HOUR - 120)
        self.assert_right()
        self.assertEqual(0, self.health()[1])
        self.at(26 * HOUR + 120)
        self.assert_wrong('26 hours')
        line, code = self.health()
        self.assertIn(' backup=stale ', line)
        self.assertIn('26 hours', line)
        self.assertEqual(1, code)

    def test_a_run_of_sixteen_days_ago_is_stale(self):
        record = self.at(16 * 24 * HOUR)
        self.assert_wrong(record['generated_at'])
        self.assertIn(' backup=stale backup_at=%s' % record['generated_at'], self.health()[0])

    def test_a_time_in_the_future_is_wrong_with_its_own_sentence(self):
        self.at(-5 * 60)
        self.assert_right()
        self.assertEqual(0, self.health()[1])
        self.at(-20 * 60)
        self.assert_wrong('in the future')
        line, code = self.health()
        self.assertIn(' backup=stale ', line)
        self.assertIn('in the future', line)
        self.assertEqual(1, code)

    def test_the_deployment_sets_the_limit(self):
        self.at(3 * HOUR)
        self.deployment(backup_max_age_hours=2)
        self.assert_wrong('2 hours')
        self.assertIn(' backup=stale ', self.health()[0])
        self.deployment(backup_max_age_hours=8760)
        self.assert_right()
        self.deployment()
        self.assert_right()

    def test_a_setting_that_is_no_whole_number_in_range_is_refused_with_a_sentence(self):
        self.at(60)
        for bad in (0, 8761, -1, 2.5, True, '26', None, [26]):
            with self.subTest(setting=bad):
                self.deployment(backup_max_age_hours=bad)
                self.assert_wrong('backup_max_age_hours in deployment.private.json must be a whole number from 1 to 8760')
                line, code = self.health()
                self.assertEqual(1, code)
                self.assertNotIn(' backup=complete ', line)
                self.assertIn('backup_max_age_hours', line)

    def test_the_option_sets_the_limit_for_one_call(self):
        self.at(3 * HOUR)
        self.assert_wrong('2 hours', '--max-age-hours', '2')
        self.assert_right('--max-age-hours', '4')
        self.deployment(backup_max_age_hours=2)
        self.assert_right('--max-age-hours', '4')
        for bad in ('0', '8761', '2.5', 'x'):
            code, _, err = self.admin('backup-status', '--require-complete', '--max-age-hours', bad)
            self.assertNotEqual(0, code)
            self.assertIn('whole number from 1 to 8760', err)
        code, _, err = self.admin('backup-status', '--max-age-hours', '4')
        self.assertNotEqual(0, code)
        self.assertIn('--require-complete', err)

    def test_the_age_does_not_stop_a_copy_that_judges_what_is_there(self):
        self.at(16 * 24 * HOUR)
        code, _, err = self.admin('backup-copy', str(Path(self.temp.name) / 'copy'), '--all-or-nothing')
        self.assertEqual(0, code, err)

    def test_health_still_says_the_service_is_up(self):
        """orc.sh start, the warm-up and the drill wait for this pattern and nothing else."""
        self.at(16 * 24 * HOUR)
        line, _ = self.health()
        self.assertIn(' backup=stale ', line)
        self.assertTrue(fnmatch.fnmatch(line, '*db=up*web=up*'), line)

    def verify(self):
        import office_service
        import office_verify
        install = Path(self.temp.name) / 'install'
        release = install / 'releases' / 'r1'
        if not release.is_dir():
            (release / 'kit').mkdir(parents=True)
            (release / 'manifest.json').write_text(json.dumps({'build_id': 'r1', 'source_commit': 'c' * 40}))
            (install / 'current').symlink_to('releases/r1')
        out = io.StringIO()
        with mock.patch.object(office_verify, 'report',
                               return_value={'source_commit': 'c' * 40, 'build_id': 'r1', 'version': '0'}), \
                mock.patch.object(office_verify, 'bundled_bd', return_value={'pin': 'bd', 'starts': True, 'says': 'bd'}), \
                mock.patch.object(office_service, 'private_root', side_effect=Path), \
                mock.patch.object(office_service, '_database_ready', return_value=True), \
                mock.patch.object(office_service, '_web_probe', return_value=(True, '')), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = office_verify.main(['--install-root', str(install), '--root', str(self.root), '--port', '1'])
        return code, json.loads(out.getvalue())

    def test_office_verify_says_stale_and_is_not_stopped_by_it(self):
        """The drill restores the newest copy, however old, and asks office_verify whether it runs."""
        self.at(16 * 24 * HOUR)
        code, record = self.verify()
        self.assertIn(' backup=stale ', record['health'])
        self.assertEqual(1, record['health_exit'])
        self.assertEqual(0, code)
        self.write_record(scope='named')
        code, record = self.verify()
        self.assertIn(' backup=incomplete ', record['health'])
        self.assertEqual(1, code)


class WebStatePair(Runtime):
    """P4, P5 and ruling 4."""

    def first_pair(self):
        """A complete run with the first day's web state; its two halves, an hour old."""
        self.web_state()
        code, _, err = self.backup('--all')
        self.assertEqual(0, code, err)
        self.when = time.time() - HOUR
        for name in (JSON_HALF, RECORDS_HALF):
            os.utime(str(self.backups / name), (self.when, self.when))
        return self.halves()

    def assert_old_pair_stays(self, before, outcome):
        code, out, err = outcome
        self.assertNotEqual(0, code, out + err)
        self.assertEqual(before, self.halves())
        entry = self.record()['http_state']
        self.assertEqual('degraded', entry['status'])
        self.assertIn(stamp(self.when), entry['reason'])
        self.assertEqual('incomplete', self.record()['status'])
        self.assert_no_temporaries()
        code, _, err = self.admin('backup-status', '--require-complete')
        self.assertNotEqual(0, code)
        self.assertIn('web state', err)

    def test_a_records_copy_that_fails_leaves_the_old_pair(self):
        before = self.first_pair()
        self.web_state('{"schema_version": 1, "day": "second"}', row='second')
        with mock.patch.object(admin, 'copy_sqlite_consistently', return_value='no sqlite here'):
            self.assert_old_pair_stays(before, self.backup('--all'))
        self.assertIn('no sqlite here', self.record()['http_state']['reason'])

    def test_a_records_copy_that_raises_leaves_the_old_pair(self):
        before = self.first_pair()
        self.web_state('{"schema_version": 1, "day": "second"}', row='second')
        with mock.patch.object(admin, 'copy_sqlite_consistently', side_effect=OSError('disk error')):
            self.assert_old_pair_stays(before, self.backup('--all'))

    def test_a_second_rename_that_fails_puts_the_first_back(self):
        before = self.first_pair()
        self.web_state('{"schema_version": 1, "day": "second"}', row='second')
        real = os.replace

        def replace(source, target, **options):
            if Path(target).name == RECORDS_HALF:
                raise OSError('the rename failed')
            return real(source, target, **options)
        with mock.patch.object(os, 'replace', side_effect=replace):
            self.assert_old_pair_stays(before, self.backup('--all'))

    def test_a_named_state_without_records_leaves_the_old_pair(self):
        before = self.first_pair()
        lone = self.web_state('{"schema_version": 1, "day": "second"}', records=False,
                              folder=Path(self.temp.name) / 'named')
        self.assert_old_pair_stays(before, self.backup('--all', '--http-state', str(lone)))
        self.assertIn('has no records file beside it', self.record()['http_state']['reason'])

    def test_the_default_state_that_lost_its_records_leaves_the_old_pair(self):
        before = self.first_pair()
        self.web_state('{"schema_version": 1, "day": "second"}', records=False)
        self.assert_old_pair_stays(before, self.backup('--all'))

    def test_without_an_older_records_copy_the_json_half_is_copied_as_before(self):
        self.web_state(records=False)
        code, _, err = self.backup('--all')                                # ruling 10: at the usual place too
        self.assertNotEqual(0, code, err)
        self.assertEqual('degraded', self.record()['http_state']['status'])
        self.assertIn('has no records file beside it', self.record()['http_state']['reason'])
        self.assertEqual([JSON_HALF], list(self.halves()))
        lone = self.web_state('{"day": "named"}', records=False, folder=Path(self.temp.name) / 'named')
        code, _, err = self.backup('--all', '--http-state', str(lone))
        self.assertNotEqual(0, code)
        self.assertEqual({JSON_HALF: b'{"day": "named"}'}, self.halves())

    def test_the_temporary_copies_are_private_from_their_first_byte(self):
        self.first_pair()
        self.web_state('{"schema_version": 1, "day": "second"}', row='second')
        import shutil
        real, sqlite, modes = shutil.copyfile, admin.copy_sqlite_consistently, []

        def copyfile(source, target, **options):
            if Path(target).parent == self.backups:
                modes.append(Path(target).stat().st_mode & 0o777 if Path(target).exists() else None)
            return real(source, target, **options)

        def records(source, target):
            modes.append(target.stat().st_mode & 0o777 if target.exists() else None)
            return sqlite(source, target)
        with mock.patch.object(shutil, 'copyfile', side_effect=copyfile), \
                mock.patch.object(admin, 'copy_sqlite_consistently', side_effect=records):
            code, _, err = self.backup('--all')
        self.assertEqual(0, code, err)
        self.assertEqual([0o600] * 3, modes, 'the JSON half, the records half and the copy kept of the first one')
        base = sqlite3.connect(str(self.backups / RECORDS_HALF))
        try:
            self.assertEqual([('second',)], base.execute('SELECT value FROM rows').fetchall())
        finally:
            base.close()

    def test_the_record_carries_the_sha256_of_both_halves(self):
        self.first_pair()
        self.assertEqual({name: sha(self.backups / name) for name in (JSON_HALF, RECORDS_HALF)},
                         {item['name']: item.get('sha256') for item in self.record()['http_state']['files']})

    def test_two_halves_of_different_runs_are_found(self):
        self.first_pair()
        self.assertEqual(0, self.admin('backup-status', '--require-complete')[0])
        for name in (JSON_HALF, RECORDS_HALF):
            with self.subTest(half=name):
                kept = (self.backups / name).read_bytes()
                for other in (kept + b' ', bytes(reversed(kept))):         # as a kill between the renames leaves
                    (self.backups / name).write_bytes(other)               # it; of the same size only the sum tells
                    code, _, err = self.admin('backup-status', '--require-complete')
                    self.assertNotEqual(0, code)
                    self.assertIn('backups/%s is not' % name, err)
                self.assertIn(' backup=incomplete ', self.health()[0])
                (self.backups / name).unlink()
                code, _, err = self.admin('backup-status', '--require-complete')
                self.assertNotEqual(0, code)
                self.assertIn('backups/%s is missing' % name, err)
                (self.backups / name).write_bytes(kept)
        self.assertEqual(0, self.admin('backup-status', '--require-complete')[0])

    def test_a_record_without_sums_is_no_fault(self):
        self.first_pair()
        record = self.record()
        for item in record['http_state']['files']:
            item.pop('sha256', None)
        (self.backups / admin.BACKUP_STATUS_NAME).write_text(json.dumps(record), encoding='utf-8')
        kept = (self.backups / JSON_HALF).read_bytes()
        (self.backups / JSON_HALF).write_bytes(bytes(reversed(kept)))
        code, _, err = self.admin('backup-status', '--require-complete')
        self.assertEqual(0, code, err)
        (self.backups / JSON_HALF).write_bytes(kept + b' ')                # ruling 9: the size it does have counts
        self.assertNotEqual(0, self.admin('backup-status', '--require-complete')[0])
        for item in record['http_state']['files']:
            item.pop('bytes', None)
        (self.backups / admin.BACKUP_STATUS_NAME).write_text(json.dumps(record), encoding='utf-8')
        code, _, err = self.admin('backup-status', '--require-complete')
        self.assertEqual(0, code, err)


class UsualPlace(WebStatePair):
    """P9 and ruling 10: what lies at <root>/http-state.json and is no regular file."""

    def assert_degraded(self, words):
        code, _, err = self.backup('--all')
        self.assertNotEqual(0, code)
        entry = self.record()['http_state']
        self.assertEqual('degraded', entry['status'])
        self.assertRegex(entry['reason'], words)

    def test_a_link_a_broken_link_and_a_folder(self):
        before = self.first_pair()
        live = self.root / JSON_HALF
        elsewhere = self.root / 'elsewhere.json'
        live.rename(elsewhere)
        live.symlink_to(elsewhere)
        self.assert_degraded('link')
        elsewhere.unlink()
        self.assert_degraded('link')
        live.unlink()
        live.mkdir()
        self.assert_degraded('not a regular file')
        self.assertEqual(before, self.halves())
        live.rmdir()
        code, _, err = self.backup('--all')
        self.assertEqual(0, code, err)
        self.assertEqual('absent', self.record()['http_state']['status'])
        self.assertEqual(0, self.admin('backup-status', '--require-complete')[0], 'absent is no problem')


for _name in [name for name in dir(WebStatePair) if name.startswith('test_')]:
    setattr(UsualPlace, _name, None)                                       # its fixtures only


class CopyLeavesWhatIsBad(Runtime):
    """P7, P8 and rulings 8 and 9."""

    def good_copy(self):
        self.web_state()
        self.assertEqual(0, self.backup('--all')[0])
        self.target = Path(self.temp.name) / 'off-machine'
        code, _, err = self.admin('backup-copy', str(self.target))
        self.assertEqual(0, code, err)

    def tree(self, *names):
        return {str(path.relative_to(self.target)): path.read_bytes() for name in names
                for path in ([self.target / name] if (self.target / name).is_file() else sorted((self.target / name).rglob('*')))
                if path.is_file()}

    def assert_left(self, words, *kept):
        """backup-copy copies both pairs, leaves ``kept`` and the completeness record, says so, is not 0."""
        for name in ('alpha', 'beta'):
            (self.backups / name / 'native.bin').write_bytes(b'new native ' + name.encode())
        before = self.tree(admin.BACKUP_STATUS_NAME, *kept)
        code, out, err = self.admin('backup-copy', str(self.target))
        self.assertNotEqual(0, code)
        self.assertRegex(err, r'(?m)^backup-copy skipped .*' + words)
        self.assertRegex(err.splitlines()[-1], words)
        self.assertEqual(before, self.tree(admin.BACKUP_STATUS_NAME, *kept))
        for name in ('alpha', 'beta'):
            self.assertEqual(b'new native ' + name.encode(), (self.target / name / 'native.bin').read_bytes())
        run = json.loads((self.target / admin.BACKUP_COPY_RUN_NAME).read_text(encoding='utf-8'))
        self.assertEqual(('partial', ['alpha', 'beta'], []),
                         (run['status'], [item['name'] for item in run['copied']], run['skipped']))
        self.assertRegex(json.dumps(run['left']), words)
        admin.validate_backup_copy_run(run)
        code, _, err = self.admin('backup-status', '--require-complete')
        self.assertNotEqual(0, code)
        self.assertRegex(err, words)
        for argv in (['backup-status', '--require-clean'], ['backup-copy', str(self.target), '--all-or-nothing']):
            self.assertNotEqual(0, self.admin(*argv)[0], argv)
        self.assertEqual(before, self.tree(admin.BACKUP_STATUS_NAME, *kept))

    def test_a_degraded_web_state_is_not_copied(self):
        self.good_copy()
        named = self.web_state('{"day": "bad"}', records=False, folder=Path(self.temp.name) / 'named')
        for name in (JSON_HALF, RECORDS_HALF):
            (self.backups / name).unlink()
        self.assertNotEqual(0, self.backup('--all', '--http-state', str(named))[0])
        self.assertTrue((self.backups / JSON_HALF).is_file())
        self.assert_left('web state', JSON_HALF, RECORDS_HALF)

    def test_a_web_state_that_is_not_the_recorded_one_is_not_copied(self):
        self.good_copy()
        (self.backups / RECORDS_HALF).write_bytes(b'x' * (self.backups / RECORDS_HALF).stat().st_size)
        self.assert_left('web state', JSON_HALF, RECORDS_HALF)

    def task_files_folder(self, manifest=True, content=b'one'):
        folder = self.backups / 'alpha.task-files'
        folder.mkdir(exist_ok=True)
        (folder / 'blob').write_bytes(content)
        path = folder / 'manifest.json'
        if manifest:
            path.write_text(json.dumps({'schema_version': 1, 'blobs': [], 'record_files': []}), encoding='utf-8')
        elif path.exists():
            path.unlink()

    def test_task_files_without_a_manifest_are_left(self):
        self.task_files_folder()
        self.good_copy()
        self.assertTrue((self.target / 'alpha.task-files' / 'manifest.json').is_file())
        self.task_files_folder(manifest=False, content=b'half')
        self.assert_left('task files', 'alpha.task-files')

    def record_family(self, part):
        """alpha gets a ROOMS, INTERVIEWS or STANDARDS family that its record names, and the good copy is made."""
        self.web_state()
        self.assertEqual(0, self.backup('--all')[0])
        names = ['alpha.%s.json' % part, 'alpha.%s.last-complete.json' % part]
        for name in names:
            (self.backups / name).write_text('{"generation": 1}', encoding='utf-8')
        record = self.record()
        record['projects'][0][part] = {'file': 'backups/' + names[0], 'sha256': sha(self.backups / names[0]),
                                       'last_complete': {'file': 'backups/' + names[1], 'sha256': sha(self.backups / names[1])}}
        (self.backups / admin.BACKUP_STATUS_NAME).write_text(json.dumps(record), encoding='utf-8')
        self.target = Path(self.temp.name) / 'off-machine'
        code, _, err = self.admin('backup-copy', str(self.target))
        self.assertEqual(0, code, err)
        self.assertEqual(0, self.admin('backup-status', '--require-complete')[0])
        return names

    def assert_family(self, part):
        names = self.record_family(part)
        for name in names:
            path = self.backups / name
            good = path.read_bytes()
            with self.subTest(file=name, fault='other bytes'):
                path.write_text('{"generation": 2}', encoding='utf-8')
                self.assert_left(part, *names)
            with self.subTest(file=name, fault='missing'):
                path.unlink()
                self.assert_left(part, *names)
            with self.subTest(file=name, fault='a link'):
                (self.backups / 'real').write_bytes(good)
                path.symlink_to(self.backups / 'real')
                self.assert_left(part, *names)
            path.unlink()
            path.write_bytes(good)

    def test_recorded_rooms_that_are_not_there(self):
        self.assert_family('rooms')

    def test_recorded_interviews_that_are_not_there(self):
        self.assert_family('interviews')

    def test_recorded_standards_that_are_not_there(self):
        self.assert_family('standards')

    def test_a_record_that_names_less_is_no_fault(self):
        names = self.record_family('rooms')
        record = self.record()
        del record['projects'][0]['rooms']
        (self.backups / admin.BACKUP_STATUS_NAME).write_text(json.dumps(record), encoding='utf-8')
        (self.backups / names[0]).write_text('{"generation": 2}', encoding='utf-8')
        self.assertEqual(0, self.admin('backup-status', '--require-complete')[0])
        self.assertEqual(0, self.admin('backup-copy', str(self.target))[0])


class RestoreSaysTheAge(Runtime):
    """P6 and ruling 5."""

    def setUp(self):
        super().setUp()
        self.deployment(unit='none', port='3306')
        for name, value in (('backup_lifecycle_void_family', {}), ('restore_lifecycle_void_family', False),
                            ('sql', '')):
            patcher = mock.patch.object(admin, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def restore(self, *extra):
        def made(root, name, **options):
            (root / 'projects' / name).mkdir(parents=True, exist_ok=True)
        with mock.patch.object(admin, 'add_project', side_effect=made), \
                mock.patch.object(admin, 'run_bd', side_effect=lambda root, name, args, **more: 'restored'):
            code, out, err = self.admin('restore-new', 'alpha', 'fresh', *extra)
        self.assertIn('Restored only into the newly created project', out, err)
        self.code = code
        return out, err

    def entry_at(self, when):
        record = self.write_record()
        record['projects'][0]['completed_at'] = stamp(when)
        self.write_record(projects=record['projects'])

    def test_the_time_and_the_age_from_the_run_record(self):
        when = time.time() - 5 * HOUR - 90
        self.entry_at(when)
        out, err = self.restore()
        line = next((line for line in out.splitlines() if stamp(when) in line), '')
        self.assertIn('5 h 01 min old', line)
        self.assertIn('backup-status.json', line)
        self.assertNotIn('in the future', out + err)

    def test_without_a_record_the_file_time_of_the_sidecar(self):
        self.pair('alpha')
        when = time.time() - 50 * HOUR - 30
        os.utime(str(self.backups / 'alpha.coordination.json'), (when, when))
        out, err = self.restore()
        line = next((line for line in out.splitlines() if stamp(when) in line), '')
        self.assertIn('50 h 00 min old', line)
        self.assertIn('the file time of backups/alpha.coordination.json', line)

    def test_a_time_in_the_future_is_a_warning_and_no_age(self):
        when = time.time() + 3 * HOUR + 90
        self.entry_at(when)
        out, err = self.restore()
        line = next((line for line in out.splitlines() if stamp(when) in line), '')
        self.assertNotEqual('', line, out)
        self.assertNotIn(' old', line)
        self.assertRegex(err, r'WARNING: .*3 h 01 min in the future')

    def test_the_web_state_from_the_future_has_no_age_either(self):
        self.web_state()
        self.backup('--all')
        when = int((self.backups / JSON_HALF).stat().st_mtime)
        state = json.dumps({'schema_version': __import__('http_auth').SCHEMA_VERSION})
        (self.backups / JSON_HALF).write_text(state, encoding='utf-8')
        os.utime(str(self.backups / JSON_HALF), (when, when))
        (self.backups / admin.BACKUP_STATUS_NAME).unlink()
        text = admin.restore_http_state(self.root, credentials='keep', now=when - 2 * HOUR)
        self.assertNotIn('0 h 00 min old', text)
        self.assertRegex(text, r'WARNING: .*2 h 00 min in the future')
        (self.root / JSON_HALF).unlink()
        text = admin.restore_http_state(self.root, credentials='keep', now=when + 2 * HOUR)
        self.assertIn('2 h 00 min old', text)
        self.assertNotIn('in the future', text)

    def test_failed_task_files_of_the_backup_are_said_and_the_restore_does_not_end_with_0(self):
        """P12 and ruling 13: with no folder, with the files of an earlier backup, and with half a folder."""
        import task_files
        record = self.write_record()
        record['projects'][0]['task_files'] = {'status': 'failed', 'reason': 'no space left'}
        self.write_record(projects=record['projects'], status='incomplete')
        folder = self.backups / 'alpha.task-files'
        for state in ('absent', 'earlier', 'half'):
            with self.subTest(folder=state):
                import shutil
                shutil.rmtree(str(self.root / 'projects' / 'fresh'), ignore_errors=True)
                if state == 'earlier':
                    folder.mkdir()
                    task_files._write_json(folder / task_files.MANIFEST,
                                           {'schema_version': 1, 'blobs': [], 'record_files': []})
                elif state == 'half':
                    (folder / task_files.MANIFEST).unlink()
                out, err = self.restore()
                self.assertEqual(4, self.code)
                self.assertRegex(err, r'alpha.*task files.*failed.*no space left')
        self.write_record()
        folder.rmdir()
        shutil.rmtree(str(self.root / 'projects' / 'fresh'), ignore_errors=True)
        self.restore()
        self.assertEqual(0, self.code)

    def test_a_later_run_that_failed_does_not_make_the_old_backup_look_new(self):
        """The guard puts the last complete sidecar back; its file time stays that of the backup it belongs to."""
        self.pair('alpha')
        bundle = self.backups / 'alpha.coordination.json'
        when = time.time() - 40 * HOUR - 30
        os.utime(str(bundle), (when, when))
        with self.assertRaisesRegex(RuntimeError, 'sync failed'):
            with admin.last_complete_guard(self.root, 'alpha'):
                bundle.write_text('{"schema_version": 1, "status": "pending"}', encoding='utf-8')
                raise RuntimeError('sync failed')
        out, _ = self.restore()
        self.assertIn('40 h 00 min old', out)


class RestoreCodes(RestoreSaysTheAge):
    """P14: the exit codes of restore-new, and the lines orc.sh reads."""

    def failed(self, **parts):
        record = self.write_record()
        record['projects'][0].update({part: {'status': 'failed', 'reason': reason} for part, reason in parts.items()})
        self.write_record(projects=record['projects'], status='incomplete')

    def again(self, *extra):
        shutil.rmtree(str(self.root / 'projects' / 'fresh'), ignore_errors=True)
        return self.restore(*extra)

    def assert_parts(self, err, *lines):
        self.assertEqual(4, self.code, err)
        self.assertEqual(list(lines), [line for line in err.splitlines() if line.startswith('failed part of ')])
        self.assertIn('restore-new exits 4', err.splitlines()[-1])
        self.assertNotIn('restore-new exits 3', err)

    def bad_files(self):
        """Task files of alpha that do not match their manifest."""
        import task_files
        folder = self.backups / 'alpha.task-files'
        folder.mkdir()
        task_files._write_json(folder / task_files.MANIFEST, {
            'schema_version': 1, 'blobs': [{'sha256': 'a' * 64, 'bytes': 3}], 'record_files': []})

    def interviews(self, *names):
        import interview_store
        project = Path(self.temp.name) / 'elsewhere' / 'alpha'
        project.mkdir(parents=True)
        interview_store.create(project, {'id': 'usr_' + '1' * 16, 'name': 'Coordinator'}, 'Desk', 'Intro.')
        text = json.dumps(interview_store.backup_record(project))
        for name in names:
            (self.backups / name).write_text(text, encoding='utf-8')

    def test_failed_interviews_without_an_older_copy(self):
        self.failed(interviews='interview.json is damaged')
        _, err = self.restore()
        self.assert_parts(err, 'failed part of alpha: interviews (interview.json is damaged)')
        self.assertRegex(err, r'WARNING: .*alpha.*interviews failed \(interview.json is damaged\)')

    def test_failed_interviews_with_an_older_copy_restored_in_their_place(self):
        self.failed(interviews='interview.json is damaged')
        self.interviews('alpha.interviews.last-complete.json')
        out, err = self.restore()
        self.assertIn('Restored 2 interview files from backups/alpha.interviews.last-complete.json', out)
        self.assert_parts(err, 'failed part of alpha: interviews (interview.json is damaged)')

    def test_without_interviews_is_the_choice_of_the_person(self):
        self.failed(interviews='interview.json is damaged')
        _, err = self.restore('--without-interviews')
        self.assertEqual(0, self.code, err)
        self.assertNotIn('failed part of', err)

    def test_interviews_that_are_in_the_backup_end_with_0(self):
        self.write_record()
        self.interviews('alpha.interviews.json')
        out, err = self.restore()
        self.assertIn('(current generation)', out)
        self.assertEqual(0, self.code, err)

    def test_failed_task_files(self):
        self.failed(task_files='no space left')
        self.assert_parts(self.restore()[1], 'failed part of alpha: task files (no space left)')

    def test_both_parts_are_named(self):
        self.failed(task_files='no space left', interviews='interview.json is damaged')
        self.assert_parts(self.restore()[1], 'failed part of alpha: interviews (interview.json is damaged)',
                          'failed part of alpha: task files (no space left)')
        self.assert_parts(self.again('--without-interviews')[1], 'failed part of alpha: task files (no space left)')

    def test_files_that_do_not_match_their_manifest(self):
        self.write_record()
        self.bad_files()
        _, err = self.restore()
        self.assertEqual(4, self.code, err)
        self.assertRegex(err, r'(?m)^failed part of alpha: task files \(.*does not match its manifest.*a{64} is missing')
        self.assertFalse((self.root / 'projects' / 'fresh' / '.task-files').exists())

    def test_a_reason_stays_on_its_line(self):
        self.failed(task_files='one\nfailed part of beta: interviews (x)')
        self.assert_parts(self.restore()[1], 'failed part of alpha: task files (one failed part of beta: interviews (x))')

    def rights(self):
        """The backup records an operator this runtime does not list, and the re-grant finds the lock busy."""
        bundle = self.backups / 'alpha.coordination.json'
        bundle.write_text(json.dumps(dict(json.loads(bundle.read_text(encoding='utf-8')), operators=['ops-recorded'])),
                          encoding='utf-8')
        patcher = mock.patch.object(admin, 'merge_authority', side_effect=admin.DeploymentLockBusy('busy'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rights_alone_end_with_3(self):
        self.write_record()
        self.rights()
        _, err = self.restore('--restore-operators')
        self.assertEqual(3, self.code, err)
        self.assertNotIn('failed part of', err)
        self.assertRegex(err.splitlines()[-1], r'restore-new exits 3: ')

    def test_a_failed_part_wins_over_rights_and_both_are_said(self):
        self.failed(interviews='interview.json is damaged')
        self.rights()
        _, err = self.restore('--restore-operators')
        self.assert_parts(err, 'failed part of alpha: interviews (interview.json is damaged)')
        self.assertRegex(err, r'NOT re-granted: operators .*ops-recorded')
        self.assertNotIn('the restore is complete', err)

    def test_the_help_states_the_codes(self):
        code, out, _ = self.admin('restore-new', '--help')
        self.assertEqual(0, code)
        self.assertRegex(' '.join(out.split()), r'0 restored; 3 restored, but .*; 4 restored, but a part of the backup .*; 1 failed')


class NightlyUnit(CopyLeavesWhatIsBad):
    """P15: the shell line of the unit in docs/OPERATIONS.md, and backup-copy after a backup that ended with 1."""

    def setUp(self):
        super().setUp()
        (self.root / 'projects' / 'gamma' / '.beads').mkdir(parents=True)
        (self.root / 'projects' / 'gamma' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.day = b'first '

    def pair(self, name):
        super().pair(name)
        (self.backups / name / 'native.bin').write_bytes(self.day + name.encode())

    @unittest.skipUnless(shutil.which('sh'), 'the unit runs a POSIX sh')
    def test_the_line_copies_after_0_1_and_3_only(self):
        text = (KIT / 'docs' / 'OPERATIONS.md').read_text(encoding='utf-8')
        lines = re.findall(r"(?m)^ExecStopPost=/bin/sh -c '(.*)'\r?$", text)
        self.assertEqual(1, len(lines))
        command = lines[0].replace('$$', '$')
        self.assertEqual(1, command.count('exec /usr/bin/python3 '))
        command = command.replace('exec /usr/bin/python3 ', 'echo ')
        copied = {}
        for status in ('0', '1', '3', '2', 'TERM', '', None):
            env = {key: value for key, value in os.environ.items() if key != 'EXIT_STATUS'}
            if status is not None:
                env['EXIT_STATUS'] = status
            done = subprocess.run(['sh', '-c', command], env=env, capture_output=True, text=True)
            self.assertEqual((0, ''), (done.returncode, done.stderr), status)
            copied[status] = ' backup-copy ' in done.stdout
        self.assertEqual({'0': True, '1': True, '3': True, '2': False, 'TERM': False, '': False, None: False}, copied)

    def test_a_bad_pair_costs_only_its_own_copy(self):
        self.good_copy()
        kept = ('alpha', 'alpha.coordination.json', admin.BACKUP_STATUS_NAME)
        before = self.tree(*kept)
        self.assertEqual(b'first alpha', before['alpha/native.bin'])
        self.day = b'second '

        def project(root, name):
            if name == 'alpha':
                raise RuntimeError('native sync failed')
            self.pair(name)
            return 'native output for ' + name
        with mock.patch.object(admin, 'backup_project', side_effect=project), \
                mock.patch.object(admin, 'backup_task_files', return_value={'files': 0, 'bytes': 0, 'records': 0,
                                                                            'problems': [], 'absent': True}):
            self.assertEqual(1, self.admin('backup', '--all')[0])
        code, _, err = self.admin('backup-copy', str(self.target))
        self.assertNotEqual(0, code)
        self.assertRegex(err, r'(?m)^backup-copy skipped alpha: ')
        self.assertRegex(err.splitlines()[-1], 'alpha')
        for name in ('beta', 'gamma'):
            self.assertEqual(b'second ' + name.encode(), (self.target / name / 'native.bin').read_bytes())
        self.assertEqual(before, self.tree(*kept))

    def test_a_degraded_web_state_costs_only_its_own_copy(self):
        self.good_copy()
        kept = (JSON_HALF, RECORDS_HALF, admin.BACKUP_STATUS_NAME)
        before = self.tree(*kept)
        self.assertEqual(3, len(before))
        self.day = b'second '
        self.web_state('{"schema_version": 1, "day": "second"}', records=False)
        self.assertFalse((self.root / RECORDS_HALF).exists())
        self.assertEqual(1, self.backup('--all')[0])
        code, _, err = self.admin('backup-copy', str(self.target))
        self.assertNotEqual(0, code)
        self.assertRegex(err, r'(?m)^backup-copy skipped the web state: ')
        for name in ('alpha', 'beta', 'gamma'):
            self.assertEqual(b'second ' + name.encode(), (self.target / name / 'native.bin').read_bytes())
        self.assertEqual(before, self.tree(*kept))


class OffMachineCopy(RestoreCodes, NightlyUnit):
    """P16: what restore-new says on another machine that has only the off-machine copy."""

    OLD, NEW = 'the disk was full last week', 'no space left on the disk'

    def pair(self, name):
        super().pair(name)
        path = self.backups / (name + '.coordination.json')     # each generation has its own sidecar, as a real one has
        path.write_text(json.dumps(dict(json.loads(path.read_text(encoding='utf-8')), generation=self.day.decode())),
                        encoding='utf-8')

    def own_backup(self, day, bad=(), task_files=(), interviews=(), names=('--all',), hours_ago=0):
        """``backup NAMES``; ``bad`` projects have no complete pair of this run, and ``day`` makes its sidecars."""
        self.day = day.encode() + b' '

        def project(root, name):
            if name in bad:
                raise RuntimeError('native sync failed')
            self.pair(name)
            if name in interviews:
                admin._record_interviews_backup_outcome(error=self.NEW)
            return 'native output for ' + name

        def files(root, name):
            if name in task_files:
                raise OSError(self.NEW)
            return {'files': 0, 'bytes': 0, 'records': 0, 'problems': [], 'absent': True}
        with mock.patch.object(admin, 'backup_project', side_effect=project), \
                mock.patch.object(admin, 'backup_task_files', side_effect=files), \
                mock.patch.object(admin, 'utc_stamp', return_value=stamp(time.time() - hours_ago * HOUR)):
            self.assertEqual(1 if bad else 3 if task_files or interviews else 0, self.admin('backup', *names)[0])

    def copy(self, partial=False):
        self.target = Path(self.temp.name) / 'off-machine'
        code, _, err = self.admin('backup-copy', str(self.target))
        self.assertEqual(partial, code != 0, err)

    def night(self, day, bad=(), **more):
        """``backup --all`` and ``backup-copy``."""
        self.own_backup(day, bad=bad, **more)
        self.copy(partial=bool(bad))

    def copy_record(self, change=None):
        """The copy record at the destination, after ``change``."""
        path = self.target / admin.BACKUP_COPY_RUN_NAME
        record = json.loads(path.read_text(encoding='utf-8'))
        if change is not None:
            change(record)
            path.write_text(json.dumps(record), encoding='utf-8')
        return record

    def copied(self, name, record=None):
        return next(item for item in (record or self.copy_record())['copied'] if item['name'] == name)

    def full_record_says(self, **parts):
        """The completeness record at the destination, as a full copy left it: these parts of alpha failed."""
        path = self.target / admin.BACKUP_STATUS_NAME
        record = json.loads(path.read_text(encoding='utf-8'))
        entry = next(item for item in record['projects'] if item['name'] == 'alpha')
        for part in ('task_files', 'interviews'):
            entry.pop(part, None)
        entry.update({part: {'status': 'failed', 'reason': reason} for part, reason in parts.items()})
        record['status'] = 'incomplete' if parts else 'complete'
        path.write_text(json.dumps(record), encoding='utf-8')

    def elsewhere(self, name='alpha', *extra):
        """``restore-new NAME fresh`` in a new runtime whose backups/ is the off-machine copy."""
        home = self.root, self.backups
        other = Path(self.temp.name) / 'other'
        shutil.rmtree(str(other), ignore_errors=True)
        (other / 'projects').mkdir(parents=True)
        pipes = [path.name for path in self.target.iterdir() if path.is_fifo()]     # copytree refuses a pipe
        shutil.copytree(str(self.target), str(other / 'backups'), symlinks=True, ignore=lambda *_: pipes)
        for pipe in pipes:
            os.mkfifo(str(other / 'backups' / pipe))
        self.root, self.backups = other, other / 'backups'
        try:
            self.deployment(unit='none', port='3306')

            def made(root, project, **options):
                (root / 'projects' / project).mkdir(parents=True)
            with mock.patch.object(admin, 'add_project', side_effect=made), \
                    mock.patch.object(admin, 'run_bd', side_effect=lambda root, project, args, **more: 'restored'):
                self.code, out, err = self.admin('restore-new', name, 'fresh', *extra)
        except Exception as error:
            self.fail('the restore stopped: %r' % error)
        finally:
            self.root, self.backups = home
        self.assertIn('Restored only into the newly created project', out, err)
        return out, err

    def assert_clean(self, name='alpha'):
        out, err = self.elsewhere(name)
        self.assertEqual(0, self.code, err)
        self.assertNotIn('failed', out + err)

    def test_a_partial_copy_with_failed_task_files(self):
        self.night('first')
        self.night('second', bad=['beta'], task_files=['alpha'])
        self.assertEqual('partial', self.copy_record()['status'])
        _, err = self.elsewhere()
        self.assert_parts(err, 'failed part of alpha: task files (no space left on the disk)')
        self.assertRegex(err, r'WARNING: .*alpha.*task files failed \(no space left on the disk\)')
        self.assert_clean('gamma')
        self.assert_clean('beta')

    def test_a_partial_copy_with_failed_interviews(self):
        self.night('first')
        self.interviews('alpha.interviews.last-complete.json')
        self.night('second', bad=['beta'], interviews=['alpha'])
        out, err = self.elsewhere()
        self.assert_parts(err, 'failed part of alpha: interviews (no space left on the disk)')
        self.assertIn('from backups/alpha.interviews.last-complete.json (previous complete generation; latest '
                      'interviews backup failed: no space left on the disk)', out)
        self.assert_clean('gamma')
        _, err = self.elsewhere('alpha', '--without-interviews')
        self.assertEqual(0, self.code, err)
        self.assertNotIn('failed part of', err)

    def test_a_full_copy_names_the_failed_parts_too(self):
        self.night('first', task_files=['alpha'], interviews=['alpha', 'gamma'])
        record = self.copy_record()
        self.assertEqual('complete', record['status'])
        self.assertEqual([{'part': 'task files', 'reason': self.NEW}, {'part': 'interviews', 'reason': self.NEW}],
                         self.copied('alpha', record).get('failed_parts'))
        self.assertEqual([{'part': 'interviews', 'reason': self.NEW}], self.copied('gamma', record).get('failed_parts'))
        self.assertNotIn('failed_parts', self.copied('beta', record))
        (self.target / admin.BACKUP_STATUS_NAME).unlink()
        self.assert_parts(self.elsewhere()[1], 'failed part of alpha: interviews (no space left on the disk)',
                          'failed part of alpha: task files (no space left on the disk)')

    def test_a_later_good_copy_ends_the_warning(self):
        self.night('first', task_files=['alpha'], interviews=['alpha'])
        self.assert_parts(self.elsewhere()[1], 'failed part of alpha: interviews (no space left on the disk)',
                          'failed part of alpha: task files (no space left on the disk)')
        self.interviews('alpha.interviews.json', 'alpha.interviews.last-complete.json')
        self.night('second', bad=['beta'])
        status = json.loads((self.target / admin.BACKUP_STATUS_NAME).read_text(encoding='utf-8'))
        self.assertEqual('failed', status['projects'][0]['task_files']['status'], 'the full record is the older one')
        self.assert_clean()
        self.assertIn('from backups/alpha.interviews.json (current generation)', self.elsewhere()[0])

    def test_the_age_is_that_of_the_copied_backup(self):
        self.night('first')
        self.night('second', bad=['beta'])
        now = time.time()

        def older(record):
            for item in record['copied']:
                item['generation']['completed_at'] = stamp(now - 5 * HOUR - 90)
            for item in record.get('kept', []):                 # beta, which this run skipped
                item['generation']['completed_at'] = stamp(now - 30 * HOUR - 90)
        self.copy_record(older)
        path = self.target / admin.BACKUP_STATUS_NAME
        status = json.loads(path.read_text(encoding='utf-8'))
        for entry in status['projects']:
            entry['completed_at'] = stamp(now - 50 * HOUR - 90)
        path.write_text(json.dumps(status), encoding='utf-8')
        self.assertRegex(self.elsewhere()[0], r'5 h 01 min old; completed_at in backups/backup-copy-run\.json')
        self.assertRegex(self.elsewhere('beta')[0], r'30 h 01 min old; completed_at in backups/backup-copy-run\.json')
        (self.target / admin.BACKUP_COPY_RUN_NAME).unlink()
        self.assertRegex(self.elsewhere('beta')[0], r'50 h 01 min old; completed_at in backups/backup-status\.json')

    def test_the_record_speaks_only_for_the_sidecar_it_names(self):
        """In both directions: neither its failure nor its silence counts for another pair of that name."""
        def other(record):
            self.copied('alpha', record)['generation']['coordination_sha256'] = 'a' * 64
        self.night('first')
        self.night('second', bad=['beta'], task_files=['alpha'])
        self.copy_record(other)
        self.assert_clean()
        self.night('third')
        self.copy_record(other)
        self.full_record_says(task_files=self.OLD)
        self.assert_parts(self.elsewhere()[1], 'failed part of alpha: task files (the disk was full last week)')

    def test_the_last_complete_sidecar_is_the_one_compared_when_the_restore_reads_it(self):
        self.night('first')
        self.night('second', bad=['beta'], task_files=['alpha'])
        bundle = self.target / 'alpha.coordination.json'
        shutil.copy2(str(bundle), str(self.target / admin.last_complete_sidecar_path(self.root, 'alpha').name))
        bundle.write_text('{"schema_version": 1, "status": "pending"}', encoding='utf-8')
        self.assert_parts(self.elsewhere()[1], 'failed part of alpha: task files (no space left on the disk)')

    def bad_records(self):
        """``(what, how)``: ``how`` spoils the copy record at the destination."""
        path = self.target / admin.BACKUP_COPY_RUN_NAME

        def text(value):
            return lambda: path.write_text(value, encoding='utf-8')

        def parts(value):
            return lambda: self.copy_record(lambda record: self.copied('alpha', record).update(failed_parts=value))

        def older():
            """As an older kit wrote it: nothing in it says whether a part failed."""
            def change(record):
                for item in record['copied']:
                    item.pop('failed_parts', None)
                for key in set(record) - {'schema_version', 'kind', 'status', 'generated_at', 'all_or_nothing', 'copied',
                                          'skipped', 'full_record', 'note', 'http_state', 'left'}:
                    del record[key]
            admin.validate_backup_copy_run(self.copy_record(change))

        def link():
            os.replace(str(path), str(path) + '.real')
            path.symlink_to(path.name + '.real')

        def folder():
            path.unlink()
            path.mkdir()

        def pipe():
            path.unlink()
            os.mkfifo(str(path))
        good = {'part': 'task files', 'reason': 'x'}
        yield 'an older kit', older
        yield 'missing', path.unlink
        yield 'no JSON', text('{')
        yield 'no UTF-8', lambda: path.write_bytes(b'\xff\xfe{}')
        yield 'deeply nested', text('[' * 100000)
        yield 'a list', text('[]')
        yield 'another kind', lambda: self.copy_record(lambda record: record.update(kind='x'))
        yield 'a link', link
        yield 'a folder', folder
        yield 'a pipe', pipe
        for what, value in (('an unknown part', [{'part': 'rooms', 'reason': 'x'}]), ('a part twice', [good, good]),
                            ('no reason', [{'part': 'task files'}]), ('a reason that is no text', [dict(good, reason=1)]),
                            ('an empty reason', [dict(good, reason=' ')]), ('a part that is no text', [dict(good, part=[])]),
                            ('text for the parts', 'task files'), ('an object for the parts', good),
                            ('a text in the list', ['task files']), ('nothing', None), ('an empty list', [])):
            yield 'failed parts: ' + what, parts(value)

    def test_a_bad_copy_record_counts_as_none_and_the_status_decides(self):
        """The record says the contrary of backup-status.json each time, so the answer shows which one was asked."""
        for says in ('failed', 'good'):
            self.night('first ' + says, task_files=['alpha'] if says == 'good' else ())
            self.full_record_says(**({'task_files': self.OLD} if says == 'failed' else {}))
            saved = Path(self.temp.name) / ('saved ' + says)
            self.target.rename(saved)
            for what, spoil in self.bad_records():
                with self.subTest(status=says, copy_record=what):
                    shutil.rmtree(str(self.target), ignore_errors=True)
                    shutil.copytree(str(saved), str(self.target))
                    spoil()
                    _, err = self.elsewhere()
                    if says == 'failed':
                        self.assert_parts(err, 'failed part of alpha: task files (the disk was full last week)')
                    else:
                        self.assertEqual(0, self.code, err)
            shutil.rmtree(str(self.target))
        # Without a status record either, the restore goes on as before.
        shutil.copytree(str(saved), str(self.target))
        for name in (admin.BACKUP_COPY_RUN_NAME, admin.BACKUP_STATUS_NAME):
            (self.target / name).unlink()
        self.assert_clean()

    def test_the_validator_checks_the_field(self):
        self.night('first', task_files=['alpha'])
        good = self.copy_record()
        self.assertEqual([{'part': 'task files', 'reason': self.NEW}], self.copied('alpha', good).get('failed_parts'))
        admin.validate_backup_copy_run(good)
        for what, spoil in self.bad_records():
            if what.startswith('failed parts: '):
                with self.subTest(what):
                    spoil()
                    with self.assertRaisesRegex(ValueError, 'alpha'):
                        admin.validate_backup_copy_run(self.copy_record())

    def test_a_reason_from_the_copy_record_stays_printable_and_on_its_line(self):
        self.night('first', interviews=['alpha'])
        reason = 'one\nfailed part of beta: interviews (x) \ud800\x1b[31m'
        self.copy_record(lambda record: self.copied('alpha', record).update(
            failed_parts=[{'part': 'interviews', 'reason': reason}]))
        out, err = self.elsewhere()
        self.assert_parts(err, 'failed part of alpha: interviews (one failed part of beta: interviews (x) [31m)')
        for text in (out, err):
            text.encode('utf-8')
            self.assertNotIn('\x1b', text)


class LaterRuns(OffMachineCopy):
    """P17: what a later copy run, and a later backup where the copy was put back, leave of the copy's entry."""

    TASK_FILES = 'failed part of alpha: task files (no space left on the disk)'

    def failed_then_skipped(self):
        """Night 2 copies alpha, whose task files failed; night 3 skips it. The full record is that of night 1."""
        self.night('first', hours_ago=72)
        self.night('second', bad=['beta'], task_files=['alpha'], hours_ago=48)
        self.assert_parts(self.elsewhere()[1], self.TASK_FILES)
        self.night('third', bad=['alpha'], hours_ago=24)

    def names(self, field, record=None):
        return [item['name'] for item in (record or self.copy_record()).get(field, [])]

    def test_a_project_that_is_skipped_keeps_what_its_copy_says(self):
        self.failed_then_skipped()
        for day in ('fourth', 'fifth'):
            _, err = self.elsewhere()
            self.assert_parts(err, self.TASK_FILES)
            self.night(day, bad=['alpha'])
        self.assert_parts(self.elsewhere()[1], self.TASK_FILES)
        record = self.copy_record()
        self.assertEqual((['beta', 'gamma'], ['alpha'], ['alpha']),
                         tuple(self.names(field, record) for field in ('copied', 'skipped', 'kept')))
        self.assertEqual('partial', record['status'])
        self.assertIn('kept', record['note'])
        self.night('sixth', bad=['beta'])
        self.assert_clean()
        self.assertEqual(['beta'], self.names('kept'))
        self.night('seventh')
        self.assertNotIn('kept', self.copy_record())

    def test_the_entry_of_a_good_copy_is_kept_too(self):
        """The full record says that the task files of alpha failed; the copy of night 2 is good."""
        self.night('first', task_files=['alpha'])
        self.night('second', bad=['beta'])
        self.night('third', bad=['alpha'])
        self.assertEqual(['alpha'], self.names('kept'))
        self.assert_clean()

    def test_a_run_after_a_named_backup_of_another_project_keeps_it(self):
        self.failed_then_skipped()
        self.own_backup('named', names=['gamma'])
        self.copy(partial=True)
        self.assertEqual(['alpha'], self.names('kept'))
        self.assert_parts(self.elsewhere()[1], self.TASK_FILES)

    def test_a_project_that_is_no_longer_part_of_the_run_keeps_it(self):
        self.night('first')
        self.night('second', bad=['beta'], task_files=['alpha'])
        shutil.rmtree(str(self.root / 'projects' / 'alpha'))
        self.night('third')
        record = self.copy_record()
        self.assertEqual(('complete', ['beta', 'gamma'], [], ['alpha']),
                         (record['status'],) + tuple(self.names(field, record) for field in ('copied', 'skipped', 'kept')))
        self.assert_parts(self.elsewhere()[1], self.TASK_FILES)

    def test_a_sidecar_replaced_by_hand_ends_the_entry(self):
        self.failed_then_skipped()
        bundle = self.target / 'alpha.coordination.json'
        bundle.write_text(json.dumps(dict(json.loads(bundle.read_text(encoding='utf-8')), generation='by hand')),
                          encoding='utf-8')
        self.assert_clean()                                   # the kept entry does not count
        self.night('fourth', bad=['alpha'])
        self.assertNotIn('alpha', self.names('kept'))         # and the next run does not take it along
        self.assert_clean()

    def test_the_first_skip_does_not_take_the_entry_of_a_replaced_sidecar(self):
        self.night('first')
        self.night('second', bad=['beta'], task_files=['alpha'])
        (self.target / 'alpha.coordination.json').unlink()
        self.night('third', bad=['alpha'])
        self.assertNotIn('alpha', self.names('kept'))

    def test_a_bad_old_copy_record_keeps_nothing_and_the_copy_goes_on(self):
        self.night('first')
        self.night('second', bad=['beta'], task_files=['alpha'])
        self.own_backup('third', bad=['alpha'])
        saved = Path(self.temp.name) / 'saved'
        self.target.rename(saved)
        for what, spoil in self.bad_records():
            with self.subTest(copy_record=what):
                shutil.rmtree(str(self.target), ignore_errors=True)
                shutil.copytree(str(saved), str(self.target))
                spoil()
                self.copy(partial=True)
                record = self.copy_record()
                admin.validate_backup_copy_run(record)
                self.assertEqual((['beta', 'gamma'], ['alpha']), (self.names('copied', record), self.names('skipped', record)))
                self.assertNotIn('kept', record)
                self.assertEqual(b'third gamma', (self.target / 'gamma' / 'native.bin').read_bytes())

    def test_the_validator_checks_kept_as_it_checks_copied(self):
        self.failed_then_skipped()
        good = self.copy_record()
        admin.validate_backup_copy_run(good)
        entry = good.get('kept', [None])[0]
        self.assertEqual('alpha', (entry or {}).get('name'))
        self.assertEqual([{'part': 'task files', 'reason': self.NEW}], entry.get('failed_parts'))
        for what, kept in (('empty', []), ('no list', entry), ('twice', [entry, entry]), ('a text', ['alpha']),
                           ('also copied', [dict(entry, name='gamma')]), ('no name', [dict(entry, name='../x')]),
                           ('no generation', [{'name': 'alpha'}]),
                           ('a digest that is none', [dict(entry, generation={'coordination_sha256': 'x'})]),
                           ('a time that is none', [dict(entry, generation=dict(entry['generation'], completed_at='x'))]),
                           ('an unknown part', [dict(entry, failed_parts=[{'part': 'rooms', 'reason': 'x'}])])):
            with self.subTest(what), self.assertRaises(ValueError):
                admin.validate_backup_copy_run(dict(good, kept=kept))

    # A copy that was put back into this runtime, which then makes its own backups.

    def put_back(self, *names):
        """The off-machine copy, or ``names`` of it, takes the place of what ``backups/`` holds."""
        for name in names or [path.name for path in self.target.iterdir()]:
            place = self.backups / name
            if place.is_dir():
                shutil.rmtree(str(place))
            elif place.exists():
                place.unlink()
            source = self.target / name
            (shutil.copytree if source.is_dir() else shutil.copy2)(str(source), str(self.backups / name))

    def here(self, name='alpha'):
        """``restore-new NAME fresh`` from this runtime's own ``backups/``."""
        off, self.target = getattr(self, 'target', None), self.backups
        try:
            return self.elsewhere(name)
        finally:
            self.target = off

    def test_a_newer_own_backup_of_the_same_sidecar_whose_task_files_fail(self):
        self.night('first', hours_ago=48)
        self.put_back()
        before = (self.backups / admin.BACKUP_COPY_RUN_NAME).read_bytes()
        self.own_backup('first', task_files=['alpha'])
        self.assertEqual(sha(self.target / 'alpha.coordination.json'), sha(self.backups / 'alpha.coordination.json'))
        self.assert_parts(self.here()[1], self.TASK_FILES)
        self.assertEqual(before, (self.backups / admin.BACKUP_COPY_RUN_NAME).read_bytes())

    def test_a_newer_own_backup_that_is_good_ends_the_warning_the_old_time_and_the_older_interviews(self):
        self.night('first', task_files=['alpha'], interviews=['alpha'], hours_ago=48)
        self.put_back()
        self.interviews('alpha.interviews.json', 'alpha.interviews.last-complete.json')
        out, err = self.here()
        self.assertEqual(4, self.code, err)
        self.assertIn('from backups/alpha.interviews.last-complete.json', out)
        self.assertRegex(out, r'48 h 00 min old; completed_at in backups/backup-copy-run\.json')
        self.own_backup('first', hours_ago=5)
        out, err = self.here()
        self.assertEqual(0, self.code, err)
        self.assertNotIn('failed', out + err)
        self.assertIn('from backups/alpha.interviews.json (current generation)', out)
        self.assertRegex(out, r'5 h 00 min old; completed_at in backups/backup-status\.json')

    def test_only_the_project_that_was_backed_up_leaves_its_copy_entry(self):
        self.night('zero', hours_ago=72)
        self.night('first', bad=['gamma'], task_files=['alpha', 'beta'], hours_ago=48)
        self.put_back()
        self.own_backup('first', names=['alpha'])
        _, err = self.here('alpha')
        self.assertEqual(0, self.code, err)
        self.assert_parts(self.here('beta')[1], 'failed part of beta: task files (no space left on the disk)')

    def test_a_newer_own_backup_of_another_sidecar_does_not_speak_for_the_pair_that_was_put_back(self):
        self.night('first', task_files=['alpha'], hours_ago=48)
        self.own_backup('own', hours_ago=5)
        self.put_back('alpha', 'alpha.coordination.json', admin.BACKUP_COPY_RUN_NAME)
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_an_own_pair_that_failed_leaves_the_entry_of_the_copy(self):
        self.night('zero', hours_ago=72)
        self.night('first', bad=['gamma'], task_files=['alpha'], hours_ago=48)
        self.put_back()
        self.own_backup('own', bad=['alpha'])
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_a_status_record_of_an_older_kit_does_not_decide(self):
        self.night('first', task_files=['alpha'], hours_ago=48)
        self.put_back()
        self.own_backup('first', hours_ago=5)
        path = self.backups / admin.BACKUP_STATUS_NAME
        record = json.loads(path.read_text(encoding='utf-8'))
        for entry in record['projects']:
            entry.pop('coordination_sha256', None)
        path.write_text(json.dumps(record), encoding='utf-8')
        admin.validate_backup_status(record, writing=True)
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_backup_records_the_sidecar_it_made(self):
        self.own_backup('first', bad=['beta'])
        record = self.record()
        entries = {entry['name']: entry for entry in record['projects']}
        self.assertEqual(sha(self.backups / 'alpha.coordination.json'), entries['alpha'].get('coordination_sha256'))
        self.assertNotIn('coordination_sha256', entries['beta'])
        for name, value in (('alpha', 'x'), ('alpha', None), ('alpha', 'A' * 64), ('alpha', 1), ('beta', 'a' * 64)):
            with self.subTest(name=name, value=value):
                changed = json.loads(json.dumps(record))
                next(entry for entry in changed['projects'] if entry['name'] == name)['coordination_sha256'] = value
                with self.assertRaisesRegex(ValueError, name):
                    admin.validate_backup_status(changed)


class NoClock(LaterRuns):
    """P18: which backup is the newer one, without a look at the time."""

    def own_time(self, value):
        """The own backup of alpha was made at ``value``, to the second."""
        path = self.backups / admin.BACKUP_STATUS_NAME
        record = self.record()
        record['projects'][0]['completed_at'] = value
        path.write_text(json.dumps(record), encoding='utf-8')

    def test_the_answer_is_the_same_whatever_the_clock_says(self):
        for own_fails in (True, False):
            for clock, ahead in (('behind', -2), ('the same second', 0), ('ahead', 2), ('far ahead', 40)):
                with self.subTest(own_fails=own_fails, clock=clock):
                    self.night('first', task_files=[] if own_fails else ['alpha'], hours_ago=48)
                    copied = self.copied('alpha')['generation']['completed_at']
                    self.put_back()
                    self.own_backup('first', task_files=['alpha'] if own_fails else [])
                    self.own_time(stamp(admin.utc_epoch(copied) + ahead * HOUR))
                    out, err = self.here()
                    self.assertIn('completed_at in backups/backup-status.json', out)
                    if own_fails:
                        self.assert_parts(err, self.TASK_FILES)
                    else:
                        self.assertEqual(0, self.code, err)
                    (self.backups / admin.BACKUP_COPY_RUN_NAME).unlink()

    def test_an_own_backup_from_before_the_copy_was_put_back_does_not_decide(self):
        """Neither one made with no copy record there, nor one made with that of another copy, earlier or later."""
        put_back = ('alpha', 'alpha.coordination.json', admin.BACKUP_COPY_RUN_NAME)
        for before in ('no copy record', 'another copy record'):
            for hours_ago in (50, 48, 1):
                with self.subTest(before=before, hours_ago=hours_ago):
                    if before == 'no copy record':
                        with contextlib.suppress(FileNotFoundError):
                            (self.backups / admin.BACKUP_COPY_RUN_NAME).unlink()
                    else:
                        self.night('first', hours_ago=72)
                        self.put_back(*put_back)
                    self.night('first', task_files=['alpha'], hours_ago=48)
                    self.own_backup('first', hours_ago=hours_ago)
                    self.put_back(*put_back)
                    self.assertEqual(self.copied('alpha')['generation']['coordination_sha256'],
                                     self.record()['projects'][0]['coordination_sha256'])
                    out, err = self.here()
                    self.assert_parts(err, self.TASK_FILES)
                    self.assertIn('completed_at in backups/backup-copy-run.json', out)

    def test_an_own_backup_of_another_sidecar_does_not_decide(self):
        """It names the copy record that stands there, but only the pair of the copy was put back again."""
        self.night('first', task_files=['alpha'], hours_ago=48)
        self.put_back()
        self.own_backup('own', hours_ago=5)
        self.here()
        self.assertEqual(0, self.code)
        self.put_back('alpha', 'alpha.coordination.json')
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_the_same_copy_put_back_a_second_time_does_not_end_the_own_backup(self):
        """The case docs/OPERATIONS.md names: nothing there tells it from the first time."""
        self.night('first', task_files=['alpha'], hours_ago=48)
        self.put_back()
        self.own_backup('first', hours_ago=5)
        self.put_back('alpha', 'alpha.coordination.json', admin.BACKUP_COPY_RUN_NAME)
        self.here()
        self.assertEqual(0, self.code)
        self.put_back()                                       # with its backup-status.json the copy decides
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_backup_records_the_copy_record_that_stands_there(self):
        path = self.backups / admin.BACKUP_COPY_RUN_NAME
        self.own_backup('first')
        self.assertNotIn('copy_run_sha256', self.record()['projects'][0])
        self.copy()
        self.put_back(path.name)
        self.own_backup('second', bad=['beta'])
        record = self.record()
        entries = {entry['name']: entry for entry in record['projects']}
        self.assertEqual([sha(path)] * 2, [entries[name].get('copy_run_sha256') for name in ('alpha', 'gamma')])
        self.assertNotIn('copy_run_sha256', entries['beta'])
        for name, value in (('alpha', 'x'), ('alpha', None), ('alpha', 'A' * 64), ('alpha', 1), ('beta', 'a' * 64)):
            with self.subTest(name=name, value=value):
                changed = json.loads(json.dumps(record))
                next(entry for entry in changed['projects'] if entry['name'] == name)['copy_run_sha256'] = value
                with self.assertRaisesRegex(ValueError, name):
                    admin.validate_backup_status(changed)
        os.replace(str(path), str(path) + '.real')
        for what, make in (('a link', lambda: path.symlink_to(path.name + '.real')), ('a folder', path.mkdir),
                           ('a pipe', lambda: os.mkfifo(str(path)))):
            with self.subTest(what):
                make()
                self.own_backup('third')
                self.assertNotIn('copy_run_sha256', self.record()['projects'][0])
                path.rmdir() if what == 'a folder' else path.unlink()

    def test_a_restore_reads_the_copy_record_once(self):
        self.night('first', task_files=['alpha'], interviews=['alpha'], hours_ago=48)
        self.put_back()
        good = (self.backups / admin.BACKUP_COPY_RUN_NAME).read_bytes()
        self.own_backup('first', task_files=['alpha'], interviews=['alpha'])
        import regular_file
        real, seen = regular_file.open_regular, []

        def opened(path, *more, **options):
            if Path(path).name == admin.BACKUP_COPY_RUN_NAME:
                seen.append(path)
                if len(seen) > 1:
                    Path(path).write_bytes(good + b' ')        # another record from the second read on
            return real(path, *more, **options)
        with mock.patch.object(regular_file, 'open_regular', side_effect=opened):
            out, err = self.here()
        self.assertEqual(1, len(seen))
        self.assertIn('completed_at in backups/backup-status.json', out)
        self.assert_parts(err, 'failed part of alpha: interviews (no space left on the disk)', self.TASK_FILES)


class FailedNights(NoClock):
    """P19: a night whose pair fails hides nothing of the pair that still stands, and makes nothing look better."""

    def entry(self, name='alpha'):
        return next(item for item in self.record()['projects'] if item['name'] == name)

    def change(self, change):
        path = self.backups / admin.BACKUP_STATUS_NAME
        record = self.record()
        change(record)
        path.write_text(json.dumps(record), encoding='utf-8')
        return record

    def replace_sidecar(self):
        path = self.backups / 'alpha.coordination.json'
        path.write_text(json.dumps(dict(json.loads(path.read_text(encoding='utf-8')), generation='by hand')),
                        encoding='utf-8')

    def test_three_failed_nights_and_then_a_good_one(self):
        self.own_backup('first', task_files=['alpha'], hours_ago=96)
        self.assertNotIn('standing', self.entry())
        good = self.entry()
        for day, hours_ago in (('second', 72), ('third', 48), ('fourth', 24)):
            self.own_backup(day, bad=['alpha'], hours_ago=hours_ago)
            out, err = self.here()
            self.assert_parts(err, self.TASK_FILES)
            self.assertRegex(out, r'96 h 00 min old; completed_at in backups/backup-status\.json')
            self.assertEqual('failed', self.entry()['status'])
            self.assertEqual({'completed_at': good['completed_at'], 'coordination_sha256': good['coordination_sha256'],
                              'failed_parts': [{'part': 'task files', 'reason': self.NEW}]}, self.entry().get('standing'))
            admin.validate_backup_status(self.record(), writing=True)
        self.own_backup('fifth')
        self.assertNotIn('standing', self.entry())
        self.here()
        self.assertEqual(0, self.code)

    def test_a_failed_night_after_a_good_one(self):
        self.own_backup('first', hours_ago=48)
        self.own_backup('second', bad=['alpha'], hours_ago=24)
        out, err = self.here()
        self.assertEqual(0, self.code, err)
        self.assertNotIn('failed', out + err)
        self.assertRegex(out, r'48 h 00 min old; completed_at in backups/backup-status\.json')
        self.assertEqual([], self.entry().get('standing', {}).get('failed_parts'))

    def test_the_interviews_copy_is_chosen_by_standing_too(self):
        self.own_backup('first', interviews=['alpha'], hours_ago=48)
        self.interviews('alpha.interviews.json', 'alpha.interviews.last-complete.json')
        self.own_backup('second', bad=['alpha'])
        out, err = self.here()
        self.assert_parts(err, 'failed part of alpha: interviews (no space left on the disk)')
        self.assertIn('from backups/alpha.interviews.last-complete.json', out)

    def test_a_run_that_leaves_its_mark_in_the_sidecar(self):
        """The last-complete copy is then the one that restore-new uses, and the one that stands."""
        self.own_backup('first', task_files=['alpha'], hours_ago=48)
        bundle = self.backups / 'alpha.coordination.json'
        shutil.copy2(str(bundle), str(admin.last_complete_sidecar_path(self.root, 'alpha')))
        bundle.write_text('{"schema_version": 1, "status": "pending"}', encoding='utf-8')
        self.own_backup('second', bad=['alpha'])
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_a_named_run_of_another_project_leaves_it(self):
        self.own_backup('first', task_files=['alpha'], hours_ago=48)
        self.own_backup('second', bad=['alpha'], hours_ago=24)
        before = self.entry()
        self.assertIn('standing', before)
        self.own_backup('third', names=['beta'])
        self.assertEqual(before, self.entry())
        self.assert_parts(self.here()[1], self.TASK_FILES)

    def test_a_sidecar_replaced_by_hand_between_two_nights(self):
        for nights in (0, 1):
            with self.subTest(failed_nights_before=nights):
                self.own_backup('first', task_files=['alpha'], hours_ago=72)
                for _ in range(nights):
                    self.own_backup('second', bad=['alpha'], hours_ago=48)
                    self.assertIn('standing', self.entry())
                self.replace_sidecar()
                self.own_backup('third', bad=['alpha'])
                self.assertNotIn('standing', self.entry())
                self.here()
                self.assertEqual(0, self.code)

    def test_standing_speaks_only_for_the_sidecar_it_names(self):
        self.own_backup('first', task_files=['alpha'], hours_ago=48)
        self.own_backup('second', bad=['alpha'])
        self.assertIn('standing', self.entry())
        self.replace_sidecar()
        out, err = self.here()
        self.assertEqual(0, self.code, err)
        self.assertIn('the file time of backups/alpha.coordination.json', out)
        (self.backups / 'alpha.coordination.json').unlink()   # and for none when there is none
        self.here()
        self.assertEqual(0, self.code)

    def test_an_own_backup_after_the_put_back_and_then_a_failed_night(self):
        for own_fails in (True, False):
            with self.subTest(own_fails=own_fails):
                self.night('first', task_files=[] if own_fails else ['alpha'], hours_ago=48)
                self.put_back()
                self.own_backup('first', task_files=['alpha'] if own_fails else [], hours_ago=50)
                self.own_backup('second', bad=['alpha'])
                self.assertEqual(sha(self.backups / admin.BACKUP_COPY_RUN_NAME),
                                 self.entry().get('standing', {}).get('copy_run_sha256'))
                out, err = self.here()
                self.assertRegex(out, r'50 h 00 min old; completed_at in backups/backup-status\.json')
                if own_fails:
                    self.assert_parts(err, self.TASK_FILES)
                else:
                    self.assertEqual(0, self.code, err)
                (self.backups / admin.BACKUP_COPY_RUN_NAME).unlink()

    def test_standing_from_before_the_put_back_does_not_decide(self):
        self.night('first', task_files=['alpha'], hours_ago=48)
        self.own_backup('first', hours_ago=5)
        self.put_back('alpha', 'alpha.coordination.json', admin.BACKUP_COPY_RUN_NAME)
        self.own_backup('second', bad=['alpha'])
        self.assertIn('standing', self.entry())
        out, err = self.here()
        self.assert_parts(err, self.TASK_FILES)
        self.assertIn('completed_at in backups/backup-copy-run.json', out)

    def test_status_records_without_the_new_fields(self):
        def strip(*fields):
            def change(record):
                for entry in record['projects']:
                    for field in fields:
                        entry.pop(field, None)
            return change
        for kit, fields in (('978ab7fd', ['copy_run_sha256', 'standing']),
                            ('an older one', ['copy_run_sha256', 'standing', 'coordination_sha256'])):
            with self.subTest(kit):
                self.night('first', task_files=['alpha'], hours_ago=48)
                self.put_back()
                self.own_backup('first', hours_ago=5)
                admin.validate_backup_status(self.change(strip(*fields)), writing=True)
                self.assert_parts(self.here()[1], self.TASK_FILES)              # the copy entry decides
                (self.backups / admin.BACKUP_COPY_RUN_NAME).unlink()
                out, err = self.here()                                          # no copy entry: as before
                self.assertEqual(0, self.code, err)
                self.assertIn('completed_at in backups/backup-status.json', out)
                self.own_backup('first', task_files=['alpha'], hours_ago=5)
                self.change(strip(*fields))
                self.assert_parts(self.here()[1], self.TASK_FILES)
                self.own_backup('second', bad=['alpha'])                        # this kit goes on from that record
                self.assertEqual('coordination_sha256' not in fields, 'standing' in self.entry())
                self.change(strip(*fields))
                self.assertIn('the file time of', self.here()[0])
                self.assertEqual(0, self.code)

    def test_standing_makes_nothing_look_better(self):
        self.own_backup('first', task_files=['alpha'], hours_ago=1)
        self.own_backup('second', bad=['alpha'])

        def answers():
            target = Path(self.temp.name) / 'copy'
            shutil.rmtree(str(target), ignore_errors=True)
            result = [self.admin('backup-status', '--require-complete')[::2], self.admin('backup-status', '--require-clean')[::2],
                      self.health(), self.admin('backup-copy', str(target), '--all-or-nothing')[::2],
                      self.admin('backup-copy', str(target))[::2]]
            copied = json.loads((target / admin.BACKUP_COPY_RUN_NAME).read_text(encoding='utf-8'))
            return result, [[item['name'] for item in copied[field]] for field in ('copied', 'skipped')]
        self.assertIn('standing', self.entry())
        result, projects = answers()
        for code in [item[0] for item in result if isinstance(item[0], int)] + [result[2][1]]:
            self.assertNotEqual(0, code)
        self.assertIn(' backup=incomplete ', result[2][0])
        self.assertEqual([['beta', 'gamma'], ['alpha']], projects)
        self.change(lambda record: record['projects'][0].pop('standing'))
        self.assertEqual((result, projects), answers())

    def bad_standings(self):
        good = self.entry().get('standing') or {}
        part = {'part': 'task files', 'reason': 'x'}
        yield 'nothing', None
        yield 'a text', 'x'
        yield 'a list', [good]
        yield 'empty', {}
        yield 'an unknown field', dict(good, pair='x')
        for field in ('completed_at', 'coordination_sha256', 'failed_parts'):
            yield 'without ' + field, {key: value for key, value in good.items() if key != field}
        for field in ('completed_at', 'coordination_sha256', 'copy_run_sha256'):
            for value in (None, 1, [], 'x', 'A' * 64):
                yield '%s: %r' % (field, value), dict(good, **{field: value})
        for value in (None, 'task files', part, ['task files'], [part, part], [dict(part, part='rooms')],
                      [dict(part, part=[])], [{'part': 'task files'}], [dict(part, reason=' ')], [dict(part, reason=1)]):
            yield 'failed_parts: %r' % (value,), dict(good, failed_parts=value)

    def test_a_damaged_standing_makes_the_record_invalid(self):
        self.own_backup('first', task_files=['alpha'], hours_ago=1)
        self.own_backup('second', bad=['alpha'])
        saved = self.record()
        path = self.backups / admin.BACKUP_STATUS_NAME
        target = str(Path(self.temp.name) / 'copy')

        def answers():
            def said(*argv):
                try:
                    code, out, err = self.admin(*argv)
                except ValueError as refused:                  # how the command line says it: one line, no traceback
                    code, out, err = 'refused', '', str(refused)
                return code, bool(out), len(err.splitlines())
            result = [said('backup-status'), said('backup-status', '--require-complete'), said('backup-copy', target)]
            result += [self.health()[1], self.here() and self.code]
            return result
        self.change(lambda record: record['projects'][0].update(completed_at='x'))      # invalid before this field too
        invalid = answers()
        for what, value in self.bad_standings():
            with self.subTest(what):
                path.write_text(json.dumps(saved), encoding='utf-8')
                record = self.change(lambda record: record['projects'][0].update(standing=value))
                with self.assertRaisesRegex(ValueError, 'alpha'):
                    admin.validate_backup_status(record)
        for what, value in (('nothing', None), ('a part twice', dict(saved['projects'][0].get('standing') or {}, failed_parts=[
                {'part': 'task files', 'reason': 'x'}] * 2))):
            with self.subTest(commands=what):
                path.write_text(json.dumps(saved), encoding='utf-8')
                self.change(lambda record: record['projects'][0].update(standing=value))
                self.assertEqual(invalid, answers())
                self.own_backup('third', bad=['alpha'])        # the next run replaces it, and claims nothing from it
                self.assertNotIn('standing', self.entry())

    def test_a_complete_entry_has_no_standing_and_a_failed_one_no_completion_outside_it(self):
        self.own_backup('first', task_files=['alpha'])
        self.own_backup('second', bad=['alpha'])
        record = self.record()
        standing = self.entry().get('standing')
        self.assertIsNotNone(standing)
        changed = json.loads(json.dumps(record))
        changed['projects'][1]['standing'] = standing
        with self.assertRaisesRegex(ValueError, 'beta must not carry standing'):
            admin.validate_backup_status(changed)
        for field in ('completed_at', 'coordination_sha256', 'copy_run_sha256', 'pair', 'interviews', 'rooms'):
            with self.subTest(field):
                changed = json.loads(json.dumps(record))
                changed['projects'][0][field] = standing.get(field, 'a' * 64)
                with self.assertRaisesRegex(ValueError, 'Incomplete backup status for alpha must not carry'):
                    admin.validate_backup_status(changed)


# The classes reuse the helpers of their parents, not their tests.
for _case, _parents in ((RestoreCodes, (RestoreSaysTheAge,)), (NightlyUnit, (CopyLeavesWhatIsBad,)),
                        (OffMachineCopy, (RestoreCodes, NightlyUnit)), (LaterRuns, (OffMachineCopy,)),
                        (NoClock, (LaterRuns,)), (FailedNights, (NoClock,))):
    for _name in [name for _parent in _parents for name in dir(_parent)
                  if name.startswith('test_') and name not in vars(_case)]:
        setattr(_case, _name, None)
del _case, _parents, _name      # a class under a second name would be run twice


if __name__ == '__main__':
    unittest.main()
