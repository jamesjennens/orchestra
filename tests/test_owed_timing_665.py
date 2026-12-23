"""The coordinator's lazy reconciliation and threshold-time contract (.665)."""
from datetime import datetime, timedelta, timezone
from fixture_owed_665 import OwedFixtureMixin
from test_http_web import TeamHarness
try:
    import overdue_inbox
except ImportError:
    overdue_inbox = None


class ThresholdTimeContracts(OwedFixtureMixin, TeamHarness):
    def setUp(self):
        self.assertIsNotNone(overdue_inbox, 'overdue inbox implementation is missing')
        super().setUp()
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])

    def test_late_owed_read_records_threshold_and_observation_once(self):
        answer = self.owed(self.olive)
        [item] = self.rows_for(answer)
        self.assertEqual('no-live-carrier', item.get('undelivered'))
        rows = [r for r in self.service.state['wake_requests'].values()
                if r.get('task') == self.task and r.get('reason') == 'owed-threshold']
        self.assertEqual(1, len(rows))
        expected = datetime.fromisoformat(item['since'].replace('Z', '+00:00')) + timedelta(minutes=45)
        self.assertIsNotNone(rows[0].get('crossed_at'))
        actual = datetime.fromisoformat(rows[0]['crossed_at'].replace('Z', '+00:00'))
        observed = datetime.fromisoformat(rows[0]['observed_at'].replace('Z', '+00:00'))
        self.assertEqual(expected, actual)
        self.assertAlmostEqual(self.clock[0], observed.timestamp(), delta=0.000001)
        self.assertGreater(observed, actual)
        first_id = rows[0]['id']
        self.owed(self.olive)
        rows = [r for r in self.service.state['wake_requests'].values()
                if r.get('task') == self.task and r.get('reason') == 'owed-threshold']
        self.assertEqual([first_id], [r['id'] for r in rows])
        self.assertEqual(actual, datetime.fromisoformat(rows[0]['crossed_at'].replace('Z', '+00:00')))

    def test_crossing_id_is_identical_when_first_seen_on_time_or_late(self):
        since = '2026-12-22T10:00:00Z'
        since_dt = datetime.fromisoformat(since.replace('Z', '+00:00'))
        item = {'task': 'p-1', 'source': 'episode', 'since': since, 'age_seconds': 2700}
        on_time = overdue_inbox.crossings({}, 'p', 'a', [item], 45, complete=True,
                                          now=(since_dt + timedelta(minutes=45)).timestamp())[0]
        later = overdue_inbox.crossings({}, 'p', 'a', [dict(item, age_seconds=7200)], 45, complete=True,
                                        now=(since_dt + timedelta(hours=2)).timestamp())[0]
        self.assertIsNotNone(on_time.get('crossed_at'))
        self.assertEqual(on_time['crossed_at'], later['crossed_at'])
        self.assertEqual(on_time['source'], later['source'])
        self.assertNotEqual(on_time['observed_at'], later['observed_at'])

    def test_complete_attention_read_reconciles_without_carrier_or_owed_read(self):
        reply = self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.olive)
        self.assertEqual(200, reply.status, reply.data)
        self.assertTrue(reply.data['complete'], reply.data)
        marks = self.service.state.get('wake_undelivered', {})
        self.assertEqual('no-live-carrier', overdue_inbox.undelivered(marks, self.project,
                                                                      self.ids['olive'], self.task))
        rows = [r for r in self.service.state.get('wake_requests', {}).values()
                if r.get('task') == self.task and r.get('reason') == 'owed-threshold']
        self.assertEqual(1, len(rows))

    def test_changing_threshold_after_crossing_preserves_both_times_and_identity(self):
        since = '2026-12-22T10:00:00Z'
        start = datetime.fromisoformat(since.replace('Z', '+00:00'))
        item = {'task': 'p-1', 'source': 'episode', 'since': since, 'age_seconds': 2700}
        state = {}
        first = overdue_inbox.crossings(state, 'p', 'a', [item], 45, complete=True,
                                        now=(start + timedelta(minutes=45)).timestamp())[0]
        next_item = overdue_inbox.crossings(state, 'p', 'a', [dict(item, age_seconds=7200)], 20,
                                            complete=True, now=(start + timedelta(hours=2)).timestamp())[0]
        self.assertEqual((first['source'], first['crossed_at'], first['observed_at']),
                         (next_item['source'], next_item['crossed_at'], next_item['observed_at']))

    def test_later_carrier_pass_uses_existing_request_and_times(self):
        initial = self.owed(self.olive)
        self.assertEqual(200, initial.status, initial.data)
        [before] = [r for r in self.service.state['wake_requests'].values()
                    if r.get('task') == self.task and r.get('reason') == 'owed-threshold']
        made = self.request('POST', '/v1/agents', {'name': 'TimingCarrier',
                            'working_directory': '/tmp/timing-carrier', 'projects': [self.project],
                            'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        enroll = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'parked'}
        self.assertEqual(200, self.request('PUT', base + '/enrollment', enroll, token=self.olive).status)
        reply = self.request('GET', base, token=secret)
        self.assertEqual(200, reply.status, reply.data)
        [after] = [r for r in reply.data['items'] if r.get('task') == self.task and r.get('reason') == 'owed-threshold']
        self.assertEqual((before['id'], before['crossed_at'], before['observed_at']),
                         (after['id'], after['crossed_at'], after['observed_at']))

    def test_incomplete_attention_read_does_not_reconcile(self):
        from unittest import mock
        with mock.patch.object(self.backend, 'deadline_snapshot', return_value={'items': [], 'complete': False}):
            reply = self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.olive)
        self.assertEqual(200, reply.status, reply.data)
        self.assertFalse(reply.data['complete'])
        self.assertEqual({}, self.service.state.get('wake_undelivered', {}))

    def test_attention_read_cannot_reconcile_another_actors_owed_set(self):
        reply = self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.carl)
        self.assertEqual(200, reply.status, reply.data)
        self.assertIsNone(overdue_inbox.undelivered(self.service.state.get('wake_undelivered', {}),
                                                    self.project, self.ids['olive'], self.task))

    def test_carrier_owed_snapshot_uses_observation_clock_not_auth_expiry_floor(self):
        from unittest import mock
        made = self.request('POST', '/v1/agents', {'name': 'ClockCarrier',
                            'working_directory': '/tmp/clock-carrier', 'projects': [self.project],
                            'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        enroll = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'parked'}
        self.assertEqual(200, self.request('PUT', base + '/enrollment', enroll, token=self.olive).status)
        captured = []
        def owed(project, now, actor, binding):
            captured.append(now.timestamp())
            return {'items': [], 'complete': True}
        raw = self.clock[0]
        with mock.patch.object(self.service, '_expiry_now', return_value=raw + 3600), \
             mock.patch.object(self.backend, 'owed_for_wake', side_effect=owed):
            reply = self.request('GET', base, token=secret)
        self.assertEqual(200, reply.status, reply.data)
        self.assertEqual(1, len(captured))
        self.assertAlmostEqual(raw, captured[0], delta=0.000001)

    def test_failed_store_save_keeps_neither_crossing_nor_undelivered_mark(self):
        from unittest import mock
        import http_service
        with mock.patch.object(http_service.ApiHandler, '_reconcile_owed_snapshot', return_value=None):
            healthy = self.owed(self.olive)
        self.assertEqual(200, healthy.status, healthy.data)
        self.assertIn(self.task, [row['task'] for row in healthy.data['items']])
        with mock.patch.object(self.service.store, 'save', side_effect=OSError('fixture save failure')):
            reply = self.owed(self.olive)
        self.assertEqual(200, reply.status, reply.data)
        self.assertTrue(reply.data.get('wake_error'), reply.data)
        self.assertEqual(healthy.data['items'], reply.data['items'])
        self.assertEqual({}, self.service.state.get('wake_requests', {}))
        self.assertEqual({}, self.service.state.get('wake_owed_crossings', {}))
        self.assertEqual({}, self.service.state.get('wake_undelivered', {}))
