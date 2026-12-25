"""Regressions for the r3 review, initially run against d8081176."""
import unittest
from unittest import mock
from datetime import datetime, timezone

from fixture_owed_665 import OwedFixtureMixin
from test_http_web import TeamHarness
from test_lane_nudge_carrier import CarrierCase
import wake_delivery


def append_all(test, base, secret, offers, adapter):
    for offer in offers:
        path = base + '/' + offer['id']
        claim = test.request('POST', path + '/claim', {}, token=secret)
        test.assertEqual(200, claim.status, claim.data)
        lease = claim.data['lease']
        begun = test.request('POST', path + '/begin', {'lease': lease}, token=secret)
        test.assertEqual(200, begun.status, begun.data)
        result = adapter.deliver_offer(offer)
        test.assertEqual('appended', result)
        outcome = test.request('POST', path + '/outcome', {'lease': lease, 'result': result}, token=secret)
        test.assertEqual(200, outcome.status, outcome.data)


def inbox_for(test, actor):
    import os
    import tempfile
    from pathlib import Path
    from overdue_inbox import Inbox
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    root = Path(temp.name)
    data = root / 'data'
    registry = root / 'registry'
    data.mkdir(mode=0o700)
    registry.mkdir(mode=0o700)
    return Inbox({actor: {'uid': os.getuid(), 'path': str(data)}}, registry_dir=str(registry)), data / 'inbox'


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


    def test_only_uncertain_task_retains_owed_marker(self):
        state = {}
        q = wake_delivery.Queue(state, 0)
        moves = [dict(project='p', recipient='a', task=task, source=task, reason='owed-threshold')
                 for task in ('p-unknown', 'p-gone')]
        for offer in q.observe('p', {'a'}, moves):
            lease = q.claim(offer['id'], 'carrier')
            self.assertTrue(q.begin(offer['id'], 'carrier', lease))
            self.assertTrue(q.result(offer['id'], 'carrier', lease, 'appended'))
        q = wake_delivery.Queue(state, wake_delivery.RECEIPT_RETENTION_SECONDS + 1)
        q.withdraw_unbound({('p', 'a')})
        q.observe('p', {'a'}, [], preserve_owed_for={'a': {'p-unknown'}})
        unknown = wake_delivery.identity('p', 'a', 'p-unknown', 'p-unknown', 'owed-threshold')
        gone = wake_delivery.identity('p', 'a', 'p-gone', 'p-gone', 'owed-threshold')
        self.assertIn(unknown, q.retired)
        self.assertNotIn(gone, q.retired)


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

    def test_reconciliation_index_error_preserves_display_and_reports_unavailable(self):
        import http_service
        before = self.owed(self.olive)
        self.assertEqual(200, before.status, before.data)
        with mock.patch.object(http_service.ApiHandler, '_canonical_owed_for_reconciliation',
                               side_effect=IndexError('fixture'), create=True):
            after = self.owed(self.olive)
        self.assertEqual(200, after.status, after.data)
        for field in ('items', 'unavailable', 'truncated', 'complete'):
            self.assertEqual(before.data[field], after.data[field], field)
        self.assertTrue(after.data.get('wake_error'), after.data)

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


@unittest.skipUnless(__import__('fixture_posix_665').POSIX_INBOX, 'requires POSIX inbox')
class OwedScopeConsistency(OwedFixtureMixin, TeamHarness):
    def test_display_reads_do_not_restart_a_carrier_crossing(self):
        self.service.inbox_wakes_enabled = True
        self.wait('coordinator', waiting_on_actor=self.ids['carl'])
        made = self.request('POST', '/v1/agents', {'name': 'CarrierR4', 'working_directory': '/tmp/c',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.carl)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        import os
        self.assertEqual(200, self.request('PUT', base + '/enrollment',
                         {'recipient': self.ids['carl'], 'carrier': carrier, 'kind': 'inbox',
                          'unix_uid': os.getuid()}, token=self.carl).status)
        adapter, inbox = inbox_for(self, self.ids['carl'])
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
                offers = [x for x in feed.data['items'] if x['reason'] == 'owed-threshold']
                identities.extend(x['id'] for x in offers)
                append_all(self, base, secret, offers, adapter)
                display = self.owed(self.carl)
                self.assertEqual(200, display.status, display.data)
        self.assertIn('own', scopes)
        self.assertIn('all', scopes)
        self.assertTrue(identities, 'fixture must create an overdue crossing')
        self.assertEqual(1, len(set(identities)), identities)
        self.assertEqual(1, len(inbox.read_text().splitlines()))
        ledger = [row for row in self.service.state['wake_requests'].values()
                  if row.get('reason') == 'owed-threshold' and row.get('recipient') == self.ids['carl']]
        self.assertEqual(1, len(ledger))


class BindingGuardTests(unittest.TestCase):
    @unittest.skipUnless(__import__('fixture_posix_665').POSIX_INBOX, 'requires POSIX inbox')
    def test_oversize_binding_is_refused(self):
        import os
        import tempfile
        from pathlib import Path
        from overdue_inbox import Inbox
        with tempfile.TemporaryDirectory() as temp:
            binding = Path(temp) / 'inbox-binding.json'
            binding.write_text('{"actor":"a"}' + ' ' * 1024)
            os.chmod(binding, 0o600)
            with self.assertRaises(ValueError):
                Inbox._bind_user('a', temp)

    @unittest.skipUnless(__import__('fixture_posix_665').POSIX_INBOX, 'requires POSIX inbox')
    def test_existing_binding_symlink_is_refused(self):
        import os
        import tempfile
        from pathlib import Path
        from overdue_inbox import Inbox
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'target'
            target.write_text('{"actor":"a"}')
            os.chmod(target, 0o600)
            (Path(temp) / 'inbox-binding.json').symlink_to(target)
            with self.assertRaises(OSError):
                Inbox._bind_user('a', temp)


import test_owed_r2_664 as owed_r2
from test_owed_r2_664 import append_wait, make_open_task


class EndpointScopeConsistency(owed_r2.EndpointBackendMeOwedTests):
    # Only the harness is wanted: the inherited .664 tests already run in their own module.
    for _name in unittest.defaultTestLoader.getTestCaseNames(owed_r2.EndpointBackendMeOwedTests):
        locals()[_name] = None
    del _name

    def test_display_reads_do_not_restart_a_carrier_crossing(self):
        import os
        from datetime import timedelta
        self.service.inbox_wakes_enabled = True
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc)
        row = make_open_task('alpha-r4', self.ids['olive'], now - timedelta(hours=2))
        append_wait(row, self.ids['olive'], self.ids['carl'], now - timedelta(hours=1))
        self.ep_rows['alpha'] = [row]
        made = self.request('POST', '/v1/agents', {'name': 'CarrierR4Endpoint',
                            'working_directory': '/tmp/carrier-r4', 'projects': ['alpha'], 'scopes': ['nudges']},
                            token=self.carl)
        self.assertEqual(201, made.status, made.data)
        carrier, secret = made.data['agent']['id'], made.data['credential']['secret']
        base = '/v1/projects/alpha/wake-requests'
        enrolled = self.request('PUT', base + '/enrollment',
                                {'recipient': self.ids['carl'], 'carrier': carrier, 'kind': 'inbox',
                                 'unix_uid': os.getuid()}, token=self.carl)
        self.assertEqual(200, enrolled.status, enrolled.data)
        original = self.backend.waiting_read
        def scoped(project, principal, args, actor, scope):
            result = original(project, principal, args, actor, scope)
            if scope == 'own':
                result = dict(result, items=[], total=0, stale=[], stale_count=0,
                              next_offset=None, stale_next_offset=None)
            return result
        adapter, inbox = inbox_for(self, self.ids['carl'])
        seen = []
        with mock.patch.object(self.backend, 'waiting_read', side_effect=scoped):
            for _ in range(3):
                feed = self.request('GET', base, token=secret)
                self.assertEqual(200, feed.status, feed.data)
                offers = [x for x in feed.data['items'] if x.get('reason') == 'owed-threshold']
                seen.extend(x['id'] for x in offers)
                append_all(self, base, secret, offers, adapter)
                display = self.owed(self.carl)
                self.assertEqual(200, display.status, display.data)
        self.assertTrue(seen)
        self.assertEqual(1, len(set(seen)), seen)
        self.assertEqual(1, len(inbox.read_text().splitlines()))
        ledger = [row for row in self.service.state['wake_requests'].values()
                  if row.get('reason') == 'owed-threshold' and row.get('recipient') == self.ids['carl']]
        self.assertEqual(1, len(ledger))


class ReconciliationReadConditions(OwedFixtureMixin, TeamHarness):
    def test_unbound_owed_reads_both_views_and_attention_reads_one(self):
        self.wait('coordinator', waiting_on_actor=self.ids['carl'])
        original = self.backend.waiting_read
        calls = []
        def record(project, principal, args, actor, scope):
            if project == self.project:
                calls.append((actor, scope))
            return original(project, principal, args, actor, scope)
        with mock.patch.object(self.backend, 'waiting_read', side_effect=record):
            attention = self.request('GET', '/v1/projects/%s/attention' % self.project,
                                     token=self.olive)
            self.assertEqual(200, attention.status, attention.data)
            self.assertEqual([(self.ids['olive'], 'all')], calls)
            calls.clear()
            answer = self.owed(self.carl)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual([(self.ids['carl'], 'own'), (self.ids['carl'], 'all')], calls)
            [row] = self.rows_for(answer)
            self.assertEqual('no-live-carrier', row.get('undelivered'))
