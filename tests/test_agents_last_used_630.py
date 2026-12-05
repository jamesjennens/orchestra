"""kittrial-5bb.630 r2 (codexrev M1): an old key's last use, read from the REAL roster response.

The service records a credential's last use as epoch SECONDS and returns that number (http_auth.py, the credential
view), while creation and expiry are ISO strings. r1 fed last_used to Date.parse, so a key used a minute ago read as
unused and was PRE-TICKED for revoke. This runs the real service: Alice's agent has two keys of the same scopes; the
older is used, the roster is read over HTTP, and that JSON is classified by web/js/agentsBulk.js under Node. The 24 h
in-use boundary is checked on both sides. KITTRIAL_630_WEB names another tree's web/js (failing first on r1).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unittest import mock  # noqa: E402

import test_http_agents as agents  # noqa: E402
from test_agent_credential_lifetime import Service90  # noqa: E402

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_630_WEB') or TESTS.parent / 'web' / 'js')
HOUR = 3600


class LastUsedFromTheRoster(agents.AgentHarness):
    def setUp(self):
        if not shutil.which('node'):
            self.skipTest('node is not installed')
        with mock.patch.object(agents, 'Service', Service90):
            super().setUp()
        self.tick = [self.store.now()]
        self.store.clock = lambda: self.tick[0]
        admin = self.admin_token()
        self.create_account(admin, 'alice', 'synthetic-password-1')
        self.alice = self.login('alice', 'synthetic-password-1')[0]
        self.agent, self.old_secret, made = self.agent_secret(self.alice, name='Alice agent', scopes=['read'])
        self.old_key = made['credential']['id']
        self.tick[0] += 60
        newer = self.request('POST', '/v1/agents/%s/credentials' % self.agent, {'label': 'newer', 'scopes': ['read']},
                             token=self.alice)
        self.assertEqual(201, newer.status, newer.data)
        self.new_key = newer.data['credential']['id']

    def classify(self):
        """The roster as the page reads it (GET /v1/agents?limit=100), classified by agentsBulk.js."""
        self.alice = self.login('alice', 'synthetic-password-1')[0]
        roster = self.request('GET', '/v1/agents?limit=100&unconfirmed=false', token=self.alice)
        self.assertEqual(200, roster.status, roster.data)
        agent = next(a for a in roster.data['items'] if a['id'] == self.agent)
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump({'now_ms': self.tick[0] * 1000, 'agents': [agent]}, f)
        self.addCleanup(os.unlink, f.name)
        done = subprocess.run([shutil.which('node'), str(TESTS / 'web_agents_last_used_630.mjs'),
                               (WEB / 'agentsBulk.js').as_uri(), f.name], capture_output=True, text=True, timeout=60)
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        return agent, json.loads(done.stdout.strip().splitlines()[-1])[self.agent]

    def use_old_key(self):
        used = self.request('GET', '/v1/agents/me', token=self.old_secret)
        self.assertEqual(200, used.status, used.data)

    def test_the_roster_sends_last_used_as_epoch_seconds(self):
        # The shape this test exists for; if the service ever sends ISO, the helper still reads it (below).
        self.use_old_key()
        agent, _ = self.classify()
        old = next(c for c in agent['credentials'] if c['id'] == self.old_key)
        self.assertIsInstance(old['last_used'], (int, float))

    def test_a_key_used_a_minute_ago_is_in_use_and_never_pre_ticked(self):
        self.use_old_key()
        self.tick[0] += 60
        _, seen = self.classify()
        self.assertEqual([[self.old_key, 'b', True, False]], seen['superseded'])

    def test_the_24_hour_boundary(self):
        self.use_old_key()
        self.tick[0] += int(23.9 * HOUR)
        _, inside = self.classify()
        self.assertEqual([[self.old_key, 'b', True, False]], inside['superseded'])
        self.tick[0] += int(0.2 * HOUR)
        _, outside = self.classify()
        self.assertEqual([[self.old_key, 'b', False, True]], outside['superseded'])

    def test_the_page_shows_the_moment_of_last_use(self):
        self.use_old_key()
        used_at = self.tick[0]
        _, seen = self.classify()
        shown = dict(seen['shown'])
        from datetime import datetime, timezone
        self.assertEqual(datetime.fromtimestamp(used_at, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S'), (shown[self.old_key] or '')[:19])


if __name__ == '__main__':
    unittest.main()
