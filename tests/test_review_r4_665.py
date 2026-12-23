"""Regressions for the r3 review, initially run against d8081176."""
import unittest
from unittest import mock
from datetime import datetime, timezone

from fixture_owed_665 import OwedFixtureMixin
from test_http_web import TeamHarness
from test_lane_nudge_carrier import CarrierCase
import wake_delivery


class RetiredMarkers(unittest.TestCase):
    def test_unknown_owed_age_does_not_suppress_returning_ordinary_move(self):
        state = {}
        move = dict(project='p', recipient='a', task='p-ordinary', source='s', reason='assignment')
        q = wake_delivery.Queue(state, 0)
        [offer] = q.observe('p', {'a'}, [move])
        lease = q.claim(offer['id'], 'carrier')
        self.assertTrue(q.begin(offer['id'], 'carrier', lease))
        self.assertTrue(q.result(offer['id'], 'carrier', lease, 'accepted'))
        q = wake_delivery.Queue(state, wake_delivery.RECEIPT_RETENTION_SECONDS + 1)
        q.withdraw_unbound({('p', 'a')})
        q.observe('p', {'a'}, [], preserve_owed_for={'a'})
        offers = q.observe('p', {'a'}, [move], preserve_owed_for={'a'})
        self.assertEqual(1, len(offers), 'an unknown owed age must not retain an unrelated ordinary marker')


class OwedReadRobustness(OwedFixtureMixin, TeamHarness):
    def setUp(self):
        super().setUp()
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])

    def test_bad_wake_store_does_not_hide_owed_rows(self):
        for field in ('wake_requests', 'wake_owed_crossings', 'wake_undelivered'):
            with self.subTest(field=field):
                self.service.state[field] = []
                response = self.owed(self.olive)
                self.assertEqual(200, response.status, (field, response.data))
                self.assertEqual(1, len(self.rows_for(response)))
                self.assertTrue(response.data.get('wake_error'), response.data)
                self.service.state.pop(field, None)

    def test_age_only_repeated_owed_read_does_not_save(self):
        first = self.owed(self.olive)
        self.assertEqual(200, first.status, first.data)
        with mock.patch.object(self.service.store, 'save', wraps=self.service.store.save) as saved:
            self.clock[0] += 1
            again = self.owed(self.olive)
        self.assertEqual(200, again.status, again.data)
        self.assertEqual(0, saved.call_count, 'age-only updates must not persist the wake ledger')


class InboxFiltering(CarrierCase):
    def test_inbox_feed_does_not_offer_ordinary_moves(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        actor = self.ids['carl']
        reply = self.request('PUT', path + '/enrollment',
                             {'recipient': actor, 'carrier': carrier, 'kind': 'inbox', 'unix_uid': 1234},
                             token=self.tokens['carl'])
        self.assertEqual(200, reply.status, reply.data)
        self.service.inbox_wakes_enabled = True
        ordinary = {'project': self.project, 'recipient': actor, 'task': self.project + '-normal',
                    'source': 'episode', 'reason': 'assignment', 'role': 'member'}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [ordinary], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': [], 'complete': True}):
            feed = self.request('GET', path, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        self.assertEqual([], feed.data['items'])


class AttentionWithdrawal(CarrierCase):
    def test_ended_crossing_elsewhere_does_not_keep_stale_ordinary_wake(self):
        secret, carrier = self.carrier()
        path = '/v1/projects/%s/wake-requests' % self.project
        actor = self.ids['carl']
        reply = self.request('PUT', path + '/enrollment',
                             {'recipient': actor, 'carrier': carrier, 'kind': 'parked'},
                             token=self.tokens['carl'])
        self.assertEqual(200, reply.status, reply.data)
        q = wake_delivery.Queue(self.service.state, self.service._expiry_now())
        move = dict(project=self.project, recipient=actor, task=self.project + '-stale',
                    source='old-episode', reason='assignment')
        [offer] = q.observe(self.project, {actor}, [move])
        self.service.state['wake_owed_crossings'] = {'elsewhere': {'project': 'other', 'recipient': 'other',
                                                                    'task': 'other-1', 'active': False}}
        with mock.patch.object(self.backend, 'deadline_snapshot', return_value={
                'items': [], 'complete': True, 'wake_candidates': {'items': [], 'complete': True}}):
            result = self.request('GET', '/v1/projects/%s/attention' % self.project,
                                  token=self.tokens['carl'])
        self.assertEqual(200, result.status, result.data)
        self.assertEqual('withdrawn', self.service.state['wake_requests'][offer['id']]['state'])
        self.assertEqual([], result.data.get('wake_issues', []))


class OwedScopeConsistency(OwedFixtureMixin, TeamHarness):
    def test_display_reads_do_not_restart_a_carrier_crossing(self):
        self.service.inbox_wakes_enabled = True
        self.wait('coordinator', waiting_on_actor=self.ids['carl'])
        made = self.request('POST', '/v1/agents', {'name': 'CarrierR4', 'working_directory': '/tmp/c',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.carl)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        self.assertEqual(200, self.request('PUT', base + '/enrollment',
                         {'recipient': self.ids['carl'], 'carrier': carrier, 'kind': 'parked'}, token=self.carl).status)
        identities = []
        original = self.backend.waiting_read
        scopes = []
        def scoped(project, principal, args, actor, scope):
            page = original(project, principal, args, actor, scope)
            scopes.append(scope)
            if scope == 'own':
                page = dict(page, items=[], total=0, stale=[], stale_count=0,
                            next_offset=None, stale_next_offset=None)
            return page
        with mock.patch.object(self.backend, 'waiting_read', side_effect=scoped):
            for _ in range(3):
                feed = self.request('GET', base, token=secret)
                self.assertEqual(200, feed.status, feed.data)
                identities.extend(x['id'] for x in feed.data['items'] if x['reason'] == 'owed-threshold')
                display = self.owed(self.carl)
                self.assertEqual(200, display.status, display.data)
        self.assertIn('own', scopes)
        self.assertIn('all', scopes)
        self.assertTrue(identities, 'fixture must create an overdue crossing')
        self.assertEqual(1, len(set(identities)), identities)
