"""Host reporting against disposable state while the HTTP service is running."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import admin
import http_authority

from http_auth import now_iso
from test_http_agents import ADMIN, ROOT, AgentHarness

DAY = 86400


@unittest.skipIf(os.name == 'nt', 'admin host commands use a Linux runtime path')
class AgentCredentialsEnding(AgentHarness):
    def report(self, path=None, days=14):
        return subprocess.run([sys.executable, str(ROOT / 'admin.py'), '--root', str(self.tmp_path),
                               'agent-credentials-ending', '--days', str(days),
                               '--state', str(self.store.path if path is None else path)],
                              capture_output=True, text=True, timeout=30)

    def test_host_report_uses_last_working_key_and_can_run_live_without_writes(self):
        admin = self.admin_token()
        now = self.store.now()
        self.store.clock = lambda: now
        aid, secret, first = self.agent_secret(admin, name='Working pair', scopes=['read'])
        other, _, _ = self.agent_secret(admin, name='Far away', scopes=['read'])
        disabled, _, disabled_key = self.agent_secret(admin, name='Disabled', scopes=['read'])
        issued = self.request('POST', '/v1/agents/%s/credentials' % aid, {}, token=admin)
        self.assertEqual(201, issued.status, issued.data)
        second = issued.data['credential']

        def set_end(key, days):
            end = now + days * DAY
            self.store.state['credentials'][key['id']].update(expires_at=end, agent_raw_expires_at=end)
            return now_iso(end)

        first_end = set_end(first['credential'], 2)
        second_end = set_end(second, 8)
        set_end(disabled_key['credential'], 2)
        self.store.state['agents'][disabled]['enabled'] = False
        self.store.save()
        watched = (self.store.path, self.store.records.path)

        def rows():
            before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in watched}
            result = self.report()
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual('', result.stderr)
            self.assertEqual(before, {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in watched})
            for private in (first['credential']['id'], second['id'], secret, second['secret'], other, disabled):
                self.assertNotIn(private, result.stdout)
            return json.loads(result.stdout)

        self.assertEqual([{'agent': 'Working pair', 'owner': ADMIN, 'end': second_end, 'level': 'warning'}], rows())
        set_end(second, 15)
        self.store.save()
        self.assertEqual([], rows())
        self.store.state['credentials'][second['id']]['suspended'] = {'reason': 'fixture'}
        self.store.save()
        self.assertEqual([{'agent': 'Working pair', 'owner': ADMIN, 'end': first_end, 'level': 'urgent'}], rows())
        self.assertEqual([], json.loads(self.report(days=1).stdout))

    def test_missing_or_unreadable_state_is_an_error_with_no_json(self):
        broken = self.tmp_path / 'broken.json'
        broken.write_text('{"schema_version":1,"users":[]}', encoding='utf-8')
        missing = self.tmp_path / 'missing.json'
        for path in (missing, broken):
            with self.subTest(path=path.name):
                result = self.report(path)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual('', result.stdout)
                self.assertIn('Cannot read the web service state', result.stderr)
        self.assertFalse(missing.exists())

    def test_host_prefers_the_ordinary_working_key_to_a_nudge_key(self):
        admin = self.admin_token()
        aid, _, made = self.agent_secret(admin, name='Work and nudges', scopes=['read'])
        issued = self.request('POST', '/v1/agents/%s/credentials' % aid, {'scopes': ['nudges']}, token=admin)
        self.assertEqual(201, issued.status, issued.data)
        end = self.store.now() + 2 * DAY
        work = self.store.state['credentials'][made['credential']['id']]
        work.update(expires_at=end, agent_raw_expires_at=end)
        self.store.save()
        result = self.report()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(['Work and nudges'], [row['agent'] for row in json.loads(result.stdout)])

    def key_for_report(self):
        admin = self.admin_token()
        _, _, made = self.agent_secret(admin, name='Ending work key', scopes=['read'])
        now = self.store.now()
        key = self.store.state['credentials'][made['credential']['id']]
        key.update(expires_at=now + 2 * DAY, agent_raw_expires_at=now + 2 * DAY)
        return admin, now, key

    def rows_for_report(self, days=14):
        self.store.save()
        result = self.report(days=days)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_clean_clock_needs_no_write_access_or_side_files(self):
        self.key_for_report()
        self.store.save()
        for readonly in (False, True):
            with self.subTest(readonly=readonly):
                folder = self.tmp_path / ('readonly' if readonly else 'stopped')
                folder.mkdir(mode=0o700)
                for source in (self.store.path, self.store.records.path):
                    copy = folder / source.name
                    shutil.copyfile(source, copy)
                    if readonly:
                        copy.chmod(0o400)
                before = set(folder.iterdir())
                if readonly:
                    folder.chmod(0o500)
                try:
                    result = self.report(folder / self.store.path.name)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(before, set(folder.iterdir()))
                    self.assertEqual(['Ending work key'], [r['agent'] for r in json.loads(result.stdout)])
                finally:
                    folder.chmod(0o700)

    def test_report_rechecks_clock_when_writer_starts_during_read(self):
        _, now, key = self.key_for_report()
        self.store.save()
        records = self.store.records
        before = set(self.tmp_path.iterdir())
        wal = records.path.with_name(records.path.name + '-wal')
        self.assertNotIn(wal, before)
        read = http_authority.clock_state
        with contextlib.ExitStack() as stack:
            def start_writer(db):
                snapshot = read(db)
                if not writer.called:
                    writer()
                return snapshot

            def write():
                stack.enter_context(records._connection())
                records.monotonic_now(key['expires_at'] + DAY)

            writer = mock.Mock(side_effect=write)
            with mock.patch.object(http_authority, 'clock_state', start_writer):
                rows = admin.agent_credentials_ending(self.tmp_path, str(self.store.path), 14)
            self.assertTrue(wal.exists())
            self.assertEqual([], rows)
        self.assertEqual(before, set(self.tmp_path.iterdir()))

    def test_running_writer_clock_is_visible_and_file_list_is_stable(self):
        _, now, key = self.key_for_report()
        self.store.save()
        records = self.store.records
        read = http_authority.clock_state
        with records._connection():
            records.monotonic_now(now + DAY)
            before = set(self.tmp_path.iterdir())
            self.assertIn(records.path.with_name(records.path.name + '-wal'), before)

            def write_then_read(db):
                records.monotonic_now(key['expires_at'] + DAY)
                return read(db)

            with mock.patch.object(http_authority, 'clock_state', write_then_read):
                rows = admin.agent_credentials_ending(self.tmp_path, str(self.store.path), 14)
            self.assertEqual([], rows)
            self.assertEqual(before, set(self.tmp_path.iterdir()))

    def test_missing_key_id_has_one_line_refusal(self):
        _, _, key = self.key_for_report()
        del key['id']
        self.store.save()
        result = self.report()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual('', result.stdout)
        self.assertEqual(['ValueError: Cannot read credentials in the web service state'],
                         result.stderr.splitlines())

    def test_days_refusal_names_option(self):
        for days in (0, 367, 'bad'):
            with self.subTest(days=days):
                result = self.report(days=days)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual('', result.stdout)
                self.assertIn('--days', result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    def test_host_reports_the_earlier_raw_deadline(self):
        _, now, key = self.key_for_report()
        key['expires_at'] = now + 20 * DAY
        row, = self.rows_for_report()
        self.assertEqual(now_iso(now + 2 * DAY), row['end'])

    def test_host_ignores_a_key_belonging_to_a_different_owner(self):
        admin, now, key = self.key_for_report()
        other = self.create_account(admin, 'other-owner', 'other-owner-password-1')
        foreign = dict(key, id='cred_other_owner', user_id=other, expires_at=now + 30 * DAY,
                       agent_raw_expires_at=now + 30 * DAY)
        self.store.state['credentials'][foreign['id']] = foreign
        self.assertEqual([now_iso(now + 2 * DAY)], [row['end'] for row in self.rows_for_report()])

    def test_host_omits_agents_of_disabled_owners(self):
        _, _, key = self.key_for_report()
        self.assertEqual(1, len(self.rows_for_report()))
        self.store.state['users'][key['user_id']]['disabled'] = True
        self.assertEqual([], self.rows_for_report())

    def test_host_uses_the_persisted_auth_clock_floor(self):
        _, now, key = self.key_for_report()
        key.update(expires_at=now + 12 * DAY, agent_raw_expires_at=now + 20 * DAY)
        self.store.records.monotonic_now(now + 10 * DAY)
        self.assertEqual([(now_iso(now + 12 * DAY), 'urgent')],
                         [(row['end'], row['level']) for row in self.rows_for_report(days=3)])

    def test_host_uses_the_saved_urgent_threshold(self):
        admin, _, _ = self.key_for_report()
        saved = self.request('PATCH', '/v1/admin/agent-credential-policy',
                             {'reason': 'Use warning only', 'agent_credential_urgent_days': 0}, token=admin)
        self.assertEqual(200, saved.status, saved.data)
        row, = self.rows_for_report()
        self.assertEqual('warning', row['level'])

    def test_damaged_policy_uses_policy_reader_message_without_path_hint(self):
        self.key_for_report()
        self.store.state['agent_credential_policy'] = {'schema_version': 1}
        self.store.save()
        result = self.report()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual('', result.stdout)
        self.assertEqual(["ValueError: The saved agent credential policy can't be read: "
                          'Stored agent credential policy is unreadable'],
                         result.stderr.splitlines())
        self.assertNotIn('path', result.stderr.lower())
        self.assertNotIn('read access', result.stderr.lower())
        self.assertNotIn('Traceback', result.stderr)

        sentinel = 'synthetic-policy-sentinel-981'
        self.store.state['agent_credential_policy'] = {
            'schema_version': 1, 'profile': sentinel, 'saved_from': 'profile',
            'agent_credential_days': 30, 'agent_credential_warning_days': 14,
            'agent_credential_urgent_days': 3, 'agent_credential_extend_all': False,
            'revoke_agent_credentials_on_account_change': True,
        }
        self.store.save()
        bad_profile = self.report()
        self.assertNotEqual(0, bad_profile.returncode)
        self.assertEqual('', bad_profile.stdout)
        self.assertEqual(["ValueError: The saved agent credential policy can't be read: "
                          'agent_credential_profile must be home or office'],
                         bad_profile.stderr.splitlines())
        self.assertNotIn(sentinel, bad_profile.stderr)
        self.assertNotIn('Traceback', bad_profile.stderr)

    def test_unreadable_auth_clock_keeps_state_or_clock_message(self):
        self.key_for_report()
        self.store.save()
        folder = self.tmp_path / 'bad-clock'
        folder.mkdir(mode=0o700)
        state_copy = folder / self.store.path.name
        shutil.copyfile(self.store.path, state_copy)
        (folder / self.store.records.path.name).write_bytes(b'not-a-sqlite-database')
        result = self.report(state_copy)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual('', result.stdout)
        self.assertEqual(
            ['ValueError: Cannot read the web service state or its auth clock for agent-credentials-ending. '
             'Check the service state path and read access.'],
            result.stderr.splitlines())

