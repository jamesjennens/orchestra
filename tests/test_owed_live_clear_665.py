"""A complete owed observation clears stale marks even with a live enrollment."""
from fixture_owed_665 import OwedFixtureMixin
from test_http_web import TeamHarness


class OwedLiveClear(OwedFixtureMixin, TeamHarness):
    def test_complete_empty_owed_clears_mark_without_carrier_poll(self):
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])
        row = self.rows_for(self.owed(self.olive))[0]
        self.assertEqual('no-live-carrier', row.get('undelivered'))
        made = self.request('POST', '/v1/agents', {'name': 'ClearCarrier',
                            'working_directory': '/tmp/clear-carrier', 'projects': [self.project],
                            'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        path = '/v1/projects/%s/wake-requests/enrollment' % self.project
        body = {'recipient': self.ids['olive'], 'carrier': made.data['agent']['id'], 'kind': 'parked'}
        self.assertEqual(200, self.request('PUT', path, body, token=self.olive).status)
        self.backend.state['tasks'][self.task]['comments'] = []
        self.assertEqual([], self.rows_for(self.owed(self.olive)))
        self.assertEqual({}, self.service.state.get('wake_undelivered', {}))
