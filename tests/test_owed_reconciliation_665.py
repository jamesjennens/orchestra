"""Fail-first contracts for the coordinator's 13:30Z reconciliation ruling."""
from fixture_owed_665 import OwedFixtureMixin
from test_http_web import TeamHarness
import unittest
from fixture_posix_665 import POSIX_INBOX
import wake_delivery


class ReconcileDeliveryStatus(OwedFixtureMixin, TeamHarness):
    def setUp(self):
        super().setUp()
        self.service.inbox_wakes_enabled = True
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])

    def row(self):
        return self.rows_for(self.owed(self.olive))[0]

    def test_stale_heartbeat_is_never_inactive_and_no_carrier_is_undelivered(self):
        identity = wake_delivery.identity(self.project, self.ids['olive'], 'heartbeat', None, 'carrier')
        self.service.state.setdefault('wake_heartbeats', {})[identity] = self.clock[0] - 100000
        row = self.row()
        self.assertEqual('no-live-carrier', row.get('undelivered'))
        self.assertNotEqual(True, row.get('inactive'))

    def test_ended_enrollment_is_undelivered_not_inactive(self):
        made = self.request('POST', '/v1/agents', {'name': 'Carrier', 'working_directory': '/tmp/carrier',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier = made.data['agent']['id']
        path = '/v1/projects/%s/wake-requests/enrollment' % self.project
        body = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'parked'}
        self.assertEqual(200, self.request('PUT', path, body, token=self.olive).status)
        body['kind'] = 'off'
        self.assertEqual(200, self.request('PUT', path, body, token=self.olive).status)
        row = self.row()
        self.assertEqual('enrollment-ended', row.get('undelivered'))
        self.assertNotEqual(True, row.get('inactive'))

    def test_only_verified_carrier_inactive_receipt_yields_inactive(self):
        self.assertIsNot(True, self.row().get('inactive'))
        forged = {'id': 'forged', 'project': self.project, 'recipient': self.ids['olive'], 'task': self.task,
                  'state': 'inactive', 'result': 'unavailable', 'finished_at': self.clock[0]}
        self.service.state.setdefault('wake_requests', {})['forged'] = forged
        self.assertIsNot(True, self.row().get('inactive'))
        del self.service.state['wake_requests']['forged']
        q = wake_delivery.Queue(self.service.state, self.clock[0])
        move = {'project': self.project, 'recipient': self.ids['olive'], 'task': self.task,
                'source': 'source', 'reason': 'delivery'}
        [offer] = q.observe(self.project, {self.ids['olive']}, [move])
        lease = q.claim(offer['id'], 'test-carrier')
        self.assertTrue(q.begin(offer['id'], 'test-carrier', lease))
        self.assertTrue(q.result(offer['id'], 'test-carrier', lease, 'inactive'))
        self.assertIs(True, self.row().get('inactive'))

    def test_mark_clears_after_item_leaves_owed_set(self):
        self.assertEqual('no-live-carrier', self.row().get('undelivered'))
        self.backend.state['tasks'][self.task]['comments'] = []
        self.assertEqual([], self.rows_for(self.owed(self.olive)))
        self.assertEqual({}, self.service.state.get('wake_undelivered', {}))

    def test_later_accepted_receipt_clears_inactive(self):
        state = self.service.state
        q = wake_delivery.Queue(state, self.clock[0])
        move = {'project': self.project, 'recipient': self.ids['olive'], 'task': self.task,
                'source': 'source-1', 'reason': 'delivery'}
        [offer] = q.observe(self.project, {self.ids['olive']}, [move])
        lease = q.claim(offer['id'], 'carrier')
        q.begin(offer['id'], 'carrier', lease)
        q.result(offer['id'], 'carrier', lease, 'inactive')
        self.assertIs(True, self.row().get('inactive'))
        q = wake_delivery.Queue(state, self.clock[0] + 2)
        [offer] = q.observe(self.project, {self.ids['olive']}, [dict(move, source='source-2')])
        lease = q.claim(offer['id'], 'carrier')
        q.begin(offer['id'], 'carrier', lease)
        q.result(offer['id'], 'carrier', lease, 'accepted')
        self.assertIsNot(True, self.row().get('inactive'))

    @unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
    def test_real_inbox_append_clears_existing_undelivered(self):
        import os
        self.assertEqual('no-live-carrier', self.row().get('undelivered'))
        made = self.request('POST', '/v1/agents', {'name': 'Carrier', 'working_directory': '/tmp/carrier',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier = made.data['agent']['id']
        secret = made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        enrollment = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'inbox', 'unix_uid': os.getuid()}
        self.assertEqual(200, self.request('PUT', base + '/enrollment', enrollment, token=self.olive).status)
        feed = self.request('GET', base, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        offer = next((x for x in feed.data['items'] if x['task'] == self.task and x['reason'] == 'owed-threshold'), None)
        self.assertIsNotNone(offer, feed.data)
        path = base + '/' + offer['id']
        claim = self.request('POST', path + '/claim', {}, token=secret)
        self.assertEqual(200, claim.status, claim.data)
        lease = claim.data['lease']
        self.assertEqual(200, self.request('POST', path + '/begin', {'lease': lease}, token=secret).status)
        done = self.request('POST', path + '/outcome', {'lease': lease, 'result': 'appended'}, token=secret)
        self.assertEqual(200, done.status, done.data)
        self.assertIsNone(self.row().get('undelivered'))
        enrollment.pop('unix_uid')
        enrollment['kind'] = 'off'
        self.assertEqual(200, self.request('PUT', base + '/enrollment', enrollment, token=self.olive).status)
        self.assertIsNone(self.row().get('undelivered'), 'the same crossing must not recreate the cleared mark')

    def test_crossing_without_carrier_still_creates_one_ledger_request(self):
        self.assertEqual('no-live-carrier', self.row().get('undelivered'))
        rows = [row for row in self.service.state.get('wake_requests', {}).values()
                if row.get('task') == self.task and row.get('recipient') == self.ids['olive']
                and row.get('reason') == 'owed-threshold']
        self.assertEqual(1, len(rows))
        self.assertEqual('pending', rows[0]['state'])
        self.row()
        again = [row for row in self.service.state.get('wake_requests', {}).values()
                 if row.get('task') == self.task and row.get('reason') == 'owed-threshold']
        self.assertEqual(1, len(again))

    def test_overlapping_owed_snapshots_cannot_overtake_each_other(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock
        entered = threading.Event()
        release = threading.Event()
        overtook = threading.Event()
        lock = threading.Lock()
        count = [0]
        original = self.backend.waiting_read
        def waiting(*args, **kwargs):
            with lock:
                count[0] += 1
                index = count[0]
            if index == 1:
                entered.set()
                release.wait(10)
            else:
                overtook.set()
            return original(*args, **kwargs)
        with mock.patch.object(self.backend, 'waiting_read', side_effect=waiting):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.owed, self.olive)
                self.assertTrue(entered.wait(5))
                second = pool.submit(self.owed, self.olive)
                try:
                    self.assertFalse(overtook.wait(1), 'newer owed snapshot overtook the older one')
                finally:
                    release.set()
                self.assertEqual(200, first.result().status)
                self.assertEqual(200, second.result().status)

    @unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
    def test_unattempted_request_survives_end_and_reenrollment_without_new_identity(self):
        import os
        self.row()
        made = self.request('POST', '/v1/agents', {'name': 'Carrier2', 'working_directory': '/tmp/carrier2',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        binding = {'recipient': self.ids['olive'], 'carrier': carrier, 'kind': 'inbox', 'unix_uid': os.getuid()}
        self.assertEqual(200, self.request('PUT', base + '/enrollment', binding, token=self.olive).status)
        first = self.request('GET', base, token=secret)
        offer = next((x for x in first.data['items'] if x.get('task') == self.task
                      and x.get('reason') == 'owed-threshold'), None)
        self.assertIsNotNone(offer, first.data)
        off = dict(binding, kind='off')
        off.pop('unix_uid')
        self.assertEqual(200, self.request('PUT', base + '/enrollment', off, token=self.olive).status)
        self.assertEqual('enrollment-ended', self.row().get('undelivered'))
        self.assertEqual(200, self.request('PUT', base + '/enrollment', binding, token=self.olive).status)
        next_feed = self.request('GET', base, token=secret)
        again = next((x for x in next_feed.data['items'] if x.get('task') == self.task
                      and x.get('reason') == 'owed-threshold'), None)
        self.assertIsNotNone(again, next_feed.data)
        self.assertEqual(offer['id'], again['id'])
