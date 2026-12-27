"""kittrial-p1oo: what must hold before the inbox transport is switched on (O-R665-60 and O-R665-61).

Every read here is a real one: neither ``wake_snapshot`` nor ``owed_for_wake`` is patched.
The one open assignment has no contribution, so its owed row has no start time and is an ``unknown-age`` gap.
"""
import unittest
from datetime import datetime, timedelta, timezone

from fixture_owed_665 import OwedFixtureMixin
from test_http_web import TeamHarness
import test_owed_r2_664 as native
import wake_delivery


class SwitchOnCase(OwedFixtureMixin, TeamHarness):
    def setUp(self):
        super().setUp()
        self.service.inbox_wakes_enabled = True
        self.base = '/v1/projects/%s/wake-requests' % self.project
        self.actor = self.ids['carl']
        made = self.request('POST', '/v1/agents', {'name': 'SwitchOnCarrier', 'working_directory': '/tmp/p1oo',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.carl)
        self.assertEqual(201, made.status, made.data)
        self.carrier_id, self.secret = made.data['agent']['id'], made.data['credential']['secret']

    def enroll(self, kind):
        binding = {'recipient': self.actor, 'carrier': self.carrier_id, 'kind': kind}
        if kind == 'inbox':
            binding['unix_uid'] = 1234
        answer = self.request('PUT', self.base + '/enrollment', binding, token=self.carl)
        self.assertEqual(200, answer.status, answer.data)

    def feed(self):
        answer = self.request('GET', self.base, token=self.secret)
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(answer.data['complete'], answer.data)
        return answer.data

    def attention(self):
        answer = self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.carl)
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(answer.data['complete'], answer.data)
        self.assertNotIn('wake_error', answer.data)
        return answer.data

    def ordinary(self, items):
        return [item['id'] for item in items if item.get('task') == self.task and item['reason'] == 'assignment']

    def stored(self):
        return [row for row in self.service.state.get('wake_requests', {}).values()
                if row['recipient'] == self.actor and row['reason'] != 'owed-threshold']

    def step(self, key, step, **payload):
        return self.request('POST', '%s/%s/%s' % (self.base, key, step), payload, token=self.secret)

    def deliver(self, key, result):
        lease = self.step(key, 'claim').data['lease']
        self.assertEqual(200, self.step(key, 'begin', lease=lease).status)
        answer = self.step(key, 'outcome', lease=lease, result=result)
        self.assertEqual(200, answer.status, answer.data)


class OrdinaryWakeReturns(SwitchOnCase):
    """O-R665-60: parked, then inbox, then parked."""

    def test_parked_inbox_parked_offers_hides_and_offers_again(self):
        offers = []
        for kind in ('parked', 'inbox', 'parked'):
            self.enroll(kind)
            offers.append(self.ordinary(self.feed()['items']))
        self.assertEqual(1, len(offers[0]))
        self.assertEqual([offers[0], [], offers[0]], offers)

    def test_an_attention_read_under_the_inbox_binding_does_not_delay_the_return(self):
        self.enroll('parked')
        offered = self.ordinary(self.feed()['items'])
        self.assertEqual(1, len(offered))
        self.enroll('inbox')
        self.attention()
        self.assertEqual([], self.stored())
        self.enroll('parked')
        self.assertEqual(offered, self.ordinary(self.feed()['items']))

    def test_a_claimed_wake_returns_but_its_old_lease_and_a_delivered_wake_do_not(self):
        self.enroll('parked')
        [key] = self.ordinary(self.feed()['items'])
        lease = self.step(key, 'claim').data['lease']
        self.enroll('inbox')
        self.assertEqual([], self.ordinary(self.feed()['items']))
        self.enroll('parked')
        self.assertEqual([key], self.ordinary(self.feed()['items']))
        self.assertEqual(409, self.step(key, 'begin', lease=lease).status)
        self.deliver(key, 'accepted')
        self.enroll('inbox')
        self.feed()
        self.enroll('parked')
        self.assertEqual([], self.ordinary(self.feed()['items']))


class HiddenMoveCostsNothing(SwitchOnCase):
    """O-R665-61: the hidden ordinary move is neither stored nor polled for."""

    def test_attention_stores_no_row_for_the_hidden_move(self):
        self.enroll('inbox')
        self.attention()
        self.assertEqual([], self.stored())

    def test_gap_that_cannot_be_offered_slows_only_the_inbox_poll(self):
        self.enroll('parked')
        feed = self.feed()
        self.assertEqual(wake_delivery.ACTIVE_POLL_SECONDS, feed['poll_after'])
        self.deliver(self.ordinary(feed['items'])[0], 'accepted')
        feed = self.feed()
        # Nothing is offered now: the gap alone keeps a parked carrier on the fast poll, as before.
        self.assertEqual([], feed['items'])
        self.assertEqual([self.task], [gap['task'] for gap in feed['owed_gaps']])
        self.assertEqual(15, feed['poll_after'])
        self.enroll('inbox')
        first = self.feed()
        self.assertEqual([], first['items'])
        self.assertEqual(300, first['poll_after'])
        # The gap is still reported, also to a carrier that asks again early with its cursor.
        again = self.request('GET', self.base + '?since=' + first['cursor'], token=self.secret)
        for answer in (first, again.data):
            self.assertEqual([self.task], [gap['task'] for gap in answer.get('owed_gaps', [])], answer)
        self.assertEqual(300, again.data['poll_after'])

    def test_gap_that_can_still_become_an_offer_keeps_the_inbox_on_the_fast_poll(self):
        self.enroll('inbox')
        self.assertEqual(300, self.feed()['poll_after'])
        # Once an episode has crossed, its undelivered request is still to be offered when the time is lost.
        self.wait(self.actor)
        self.assertEqual(['owed-threshold'], [item['reason'] for item in self.feed()['items']])
        self.backend.state['tasks'][self.task]['comments'] = []
        feed = self.feed()
        self.assertEqual([self.task], [gap['task'] for gap in feed['owed_gaps']], feed)
        self.assertEqual(['pending'], [row['state'] for row in self.service.state['wake_requests'].values()
                                       if row['reason'] == 'owed-threshold'])
        self.assertEqual(15, feed['poll_after'])


class EndpointBackedSwitchOn(native.EndpointBackendMeOwedTests):
    """The same through EndpointBackend and endpoint.execute, the feed reads a deployed service makes."""
    # Only the harness is wanted: the inherited .664 tests already run in their own module.
    for _name in unittest.defaultTestLoader.getTestCaseNames(native.EndpointBackendMeOwedTests):
        locals()[_name] = None
    del _name

    def test_endpoint_feed_hides_the_assignment_and_offers_it_again(self):
        self.service.inbox_wakes_enabled = True
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc)
        self.ep_rows['alpha'] = [native.make_open_task('alpha-p1oo', self.ids['carl'], now - timedelta(hours=2))]
        made = self.request('POST', '/v1/agents', {'name': 'NativeP1oo', 'working_directory': '/tmp/native-p1oo',
                            'projects': ['alpha'], 'scopes': ['nudges']}, token=self.carl)
        self.assertEqual(201, made.status, made.data)
        base = '/v1/projects/alpha/wake-requests'
        seen = []
        for kind in ('parked', 'inbox', 'parked'):
            binding = {'recipient': self.ids['carl'], 'carrier': made.data['agent']['id'], 'kind': kind}
            if kind == 'inbox':
                binding['unix_uid'] = 1234
            answer = self.request('PUT', base + '/enrollment', binding, token=self.carl)
            self.assertEqual(200, answer.status, answer.data)
            feed = self.request('GET', base, token=made.data['credential']['secret'])
            self.assertEqual(200, feed.status, feed.data)
            self.assertTrue(feed.data['complete'], feed.data)
            self.assertEqual(['alpha-p1oo'], [gap['task'] for gap in feed.data['owed_gaps']])
            stored = [row['state'] for row in self.service.state.get('wake_requests', {}).values()]
            seen.append((stored, [item['reason'] for item in feed.data['items']], feed.data['poll_after']))
        self.assertEqual([(['pending'], ['assignment'], 15), ([], [], 300),
                          (['pending'], ['assignment'], 15)], seen)


if __name__ == '__main__':
    unittest.main()
