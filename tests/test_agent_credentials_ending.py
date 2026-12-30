"""Host reporting against disposable state while the HTTP service is running."""
import json
import os
import subprocess
import sys
import unittest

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
