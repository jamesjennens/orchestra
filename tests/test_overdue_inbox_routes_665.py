"""The inbox transport is wired to the real wake authorization and receipt path."""
import unittest
from unittest import mock
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from test_lane_nudge_carrier import CarrierCase
import wake_delivery


class InboxRouteContracts(CarrierCase):
    def test_inbox_enrollment_is_accepted_without_enabling_delivery(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        response = self.request('PUT', path + '/enrollment',
                                {'recipient': self.ids['carl'], 'carrier': carrier, 'kind': 'inbox', 'unix_uid': 1234},
                                token=self.tokens['carl'])
        self.assertEqual(200, response.status, response.data)
        move = {'project': self.project, 'recipient': self.ids['carl'], 'task': self.project + '-1',
                'source': 'episode', 'reason': 'assignment', 'role': 'member'}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [move], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', create=True,
                               return_value={'items': [], 'complete': True}):
            feed = self.request('GET', path, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        self.assertEqual([], feed.data['items'])

    def test_inbox_enrollment_refuses_two_actors_bound_to_one_unix_uid(self):
        _, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests/enrollment' % self.project
        owner = self.tokens['carl']
        first = self.request('PUT', path, {'recipient': self.ids['carl'], 'carrier': carrier,
                                           'kind': 'inbox', 'unix_uid': 1234}, token=owner)
        self.assertEqual(200, first.status, first.data)
        second = self.request('PUT', path, {'recipient': carrier, 'carrier': carrier,
                                            'kind': 'inbox', 'unix_uid': 1234}, token=owner)
        self.assertIn(second.status, (409, 422), second.data)

    def test_threshold_candidate_uses_enrolled_recipient_owed_snapshot(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        recipient = self.ids['carl']
        reply = self.request('PUT', path + '/enrollment',
                             {'recipient': recipient, 'carrier': carrier, 'kind': 'parked'},
                             token=self.tokens['carl'])
        self.assertEqual(200, reply.status, reply.data)
        since = datetime.fromtimestamp(self.service._now() - 3600, timezone.utc).isoformat()
        item = {'task': self.project + '-overdue', 'source': 'episode',
                'since': since, 'age_seconds': 2700}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', create=True,
                               return_value={'items': [item], 'complete': True}):
            feed = self.request('GET', path, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        self.assertEqual(['owed-threshold'], [row['reason'] for row in feed.data['items']])

    def test_unknown_age_is_reported_without_an_offer(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        recipient = self.ids['carl']
        self.assertEqual(200, self.request('PUT', path + '/enrollment',
                         {'recipient': recipient, 'carrier': carrier, 'kind': 'parked'},
                         token=self.tokens['carl']).status)
        item = {'task': self.project + '-no-age', 'source': 'episode', 'since': None, 'age_seconds': None}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', create=True,
                               return_value={'items': [item], 'complete': True}):
            feed = self.request('GET', path, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        self.assertEqual([], feed.data['items'])
        self.assertEqual([item['task']], [gap['task'] for gap in feed.data.get('owed_gaps', [])])

    def test_unknown_owed_age_preserves_owed_but_reconciles_ordinary_moves(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        actor = self.ids['carl']
        enrolled = self.request('PUT', path + '/enrollment',
                                {'recipient': actor, 'carrier': carrier, 'kind': 'parked'},
                                token=self.tokens['carl'])
        self.assertEqual(200, enrolled.status, enrolled.data)
        ordinary = {'project': self.project, 'recipient': actor, 'task': self.project + '-normal',
                    'source': 'assignment-episode', 'reason': 'assignment', 'role': 'member'}
        since = datetime.fromtimestamp(self.service._now() - 3600, timezone.utc).isoformat()
        owed = {'task': self.project + '-owed', 'source': 'owed-episode',
                'since': since, 'age_seconds': 2700}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [ordinary], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': [owed], 'complete': True}):
            first = self.request('GET', path, token=secret)
        self.assertEqual(200, first.status, first.data)
        ids = {row['reason']: row['id'] for row in first.data['items']}
        self.assertEqual({'assignment', 'owed-threshold'}, set(ids))
        uncertain = dict(owed, age_seconds=None)
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': [uncertain], 'complete': True}):
            second = self.request('GET', path, token=secret)
        self.assertEqual(200, second.status, second.data)
        self.assertTrue(second.data['complete'], second.data)
        self.assertEqual([owed['task']], [row['task'] for row in second.data['owed_gaps']])
        rows = self.service.state['wake_requests']
        self.assertEqual('withdrawn', rows[ids['assignment']]['state'])
        self.assertEqual('pending', rows[ids['owed-threshold']]['state'])

    def test_overlapping_carrier_scans_for_one_project_are_serialized(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        reply = self.request('PUT', path + '/enrollment',
                             {'recipient': self.ids['carl'], 'carrier': carrier, 'kind': 'parked'},
                             token=self.tokens['carl'])
        self.assertEqual(200, reply.status, reply.data)
        entered = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()
        lock = threading.Lock()
        count = [0]
        def owed(*args):
            with lock:
                count[0] += 1
                index = count[0]
            if index == 1:
                entered.set()
                release.wait(10)
            else:
                second_entered.set()
            return {'items': [], 'complete': True}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', create=True, side_effect=owed):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.request, 'GET', path, token=secret)
                self.assertTrue(entered.wait(5))
                second = pool.submit(self.request, 'GET', path, token=secret)
                try:
                    self.assertFalse(second_entered.wait(1), 'newer scan overtook the older scan')
                finally:
                    release.set()
                self.assertEqual(200, first.result().status)
                self.assertEqual(200, second.result().status)

    def test_append_outcome_has_own_name_and_is_supported(self):
        self.assertIn('appended', wake_delivery.DELIVERY_RESULTS)
        q = wake_delivery.Queue({}, 100)
        move = dict(project='p', recipient='a', task='p-1', source='s', reason='owed-threshold')
        [offer] = q.observe('p', {'a'}, [move])
        lease = q.claim(offer['id'], 'carrier')
        self.assertTrue(q.begin(offer['id'], 'carrier', lease))
        self.assertTrue(q.result(offer['id'], 'carrier', lease, 'appended'))
        self.assertEqual('appended', q.rows[offer['id']]['result'])

class WakeThresholdSettings(CarrierCase):
    def test_project_admin_can_set_threshold_but_carrier_cannot(self):
        path = '/v1/projects/%s/wake-threshold' % self.project
        denied = self.request('PUT', path, {'minutes': 20}, token=self.tokens['carl'])
        self.assertIn(denied.status, (403, 404))
        saved = self.request('PUT', path, {'minutes': 30}, token=self.tokens['olive'])
        self.assertEqual(200, saved.status, saved.data)
        self.assertEqual(30, saved.data['minutes'])
        self.assertEqual(30, self.service.state['wake_threshold_minutes'][self.project])

if __name__ == '__main__':
    unittest.main()
