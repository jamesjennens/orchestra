"""Host reporting against disposable state while the HTTP service is running."""
import json
import os
import subprocess
import sys
import unittest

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
            from http_auth import now_iso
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
