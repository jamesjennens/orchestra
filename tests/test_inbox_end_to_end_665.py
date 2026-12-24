"""A live local carrier writes the inbox, wakes the watcher, and clears the mark."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from fixture_owed_665 import OwedFixtureMixin
from fixture_posix_665 import LINUX_WATCH
from test_http_web import TeamHarness
import wake_delivery


@unittest.skipUnless(LINUX_WATCH, 'private inbox watcher requires Linux and POSIX file locking')
class InboxEndToEnd(OwedFixtureMixin, TeamHarness):
    def test_carrier_append_wakes_watcher_and_clears_owed_marker(self):
        self.assertIsNotNone(importlib.util.find_spec('overdue_inbox'))
        self.assertIsNotNone(importlib.util.find_spec('inbox_watch'))
        from overdue_inbox import Inbox
        from inbox_watch import Watch
        self.service.inbox_wakes_enabled = True
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])
        initial = self.rows_for(self.owed(self.olive))[0]
        self.assertEqual('no-live-carrier', initial.get('undelivered'))
        made = self.request('POST', '/v1/agents', {'name': 'LocalCarrier',
                            'working_directory': '/tmp/local-carrier',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier, token = made.data['agent']['id'], made.data['credential']['secret']
        path = '/v1/projects/%s/wake-requests/enrollment' % self.project
        enrollment = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'inbox', 'unix_uid': os.getuid()}
        self.assertEqual(200, self.request('PUT', path, enrollment, token=self.olive).status)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            actor = self.ids['olive']
            adapter = Inbox({actor: {'uid': os.getuid(), 'path': str(root)}}, registry_dir=str(root))
            watcher = Watch(root)
            try:
                def request(method, path, body=None):
                    result = self.request(method, path, body, token=token)
                    self.assertEqual(200, result.status, result.data)
                    return result.data
                wake_delivery.Carrier(request, self.project, {'inbox': adapter}).pass_once()
                self.assertTrue(watcher.wait(2), 'watcher did not observe the completed append')
                line = (root / 'inbox').read_text().splitlines()
                self.assertEqual(1, len(line))
                task, age = line[0].split(' ')
                self.assertEqual(self.task, task)
                self.assertGreaterEqual(int(age), 2700)
                self.assertNotIn('undelivered', self.rows_for(self.owed(self.olive))[0])
            finally:
                watcher.close()
