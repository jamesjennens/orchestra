"""kittrial-bhyw items 2 to 4 with A-P1OO-01 to -03, and A-R665-60, O-R665-62 and item 05 of kittrial-l900.

Unless a test says so, every read is a real one: neither ``wake_snapshot`` nor ``owed_for_wake`` is patched.
"""
import copy
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import http_service
import test_inbox_switch_on_p1oo as p1oo
import test_review_r4_665 as r4
import wake_delivery

DAY = wake_delivery.RECEIPT_RETENTION_SECONDS
MARK = 'no-live-carrier'


class FollowUpCase(p1oo.SwitchOnCase):
    def setUp(self):
        super().setUp()
        self.service._expiry_now = lambda: self.clock[0]     # the clock of the wake queue and of the sessions

    def later(self, seconds):
        self.clock[0] += seconds
        if seconds > 600:
            self.carl = self.login('carl', 'carl-password-1')[0]     # the idle session has expired

    def offered(self):
        return self.ordinary(self.feed()['items'])

    def the_row(self):
        rows = self.stored()
        self.assertEqual(1, len(rows), rows)
        return rows[0]

    def owed_offer(self):
        found = [item for item in self.feed()['items'] if item['reason'] == 'owed-threshold']
        self.assertEqual([self.task], [item['task'] for item in found])
        return found[0]['id']


class DamagedEnrollments(FollowUpCase):
    """A-R665-60: a damaged enrollment block answers the attention route's incomplete form, never a 500."""
    SOUND = {'project': 'p', 'recipient': 'a', 'carrier': 'c', 'owner': 'o', 'kind': 'parked'}
    KEY = wake_delivery.identity('p', 'a', 'enrollment', None, 'recipient')
    BLOCKS = ([1], 'x', {'damaged': {}}, {'damaged': 5}, [], '', None, 0,
              {'damaged': {'project': 'p'}}, {'damaged': dict(SOUND, recipient=['a'])},
              {'damaged': dict(SOUND, owner={})}, {'damaged': dict(SOUND, kind=None)},
              {'damaged': dict(SOUND, kind='inbox')}, {'damaged': dict(SOUND, kind='inbox', unix_uid='x')},
              # Each of these has one fault alone: its user, or its key.
              {KEY: dict(SOUND, kind='inbox')}, {KEY: dict(SOUND, kind='inbox', unix_uid='x')},
              {'damaged': dict(SOUND, kind='inbox', unix_uid=1234)}, {'damaged': SOUND})

    def project_attention(self, query='', token=None):
        return self.request('GET', '/v1/projects/%s/attention%s' % (self.project, query), token=token or self.carl)

    def test_a_damaged_block_reads_incomplete_with_an_error(self):
        healthy = self.project_attention()
        self.assertEqual((200, True, None), (healthy.status, healthy.data['complete'],
                                             healthy.data.get('wake_error')), healthy.data)
        for query, token in (('', self.carl), ('?scope=program', self.olive)):
            for damage in self.BLOCKS:
                with self.subTest(damage=damage, query=query):
                    self.service.state['wake_enrollments'] = copy.deepcopy(damage)
                    answer = self.project_attention(query, token)
                    self.assertEqual(200, answer.status, answer.data)
                    self.assertIs(False, answer.data['complete'], answer.data)
                    self.assertTrue(answer.data.get('wake_error'), answer.data)
                    self.assertEqual(healthy.data['items'], answer.data['items'])
                    self.assertEqual(damage, self.service.state['wake_enrollments'])

    def test_a_sound_enrollment_beside_a_damaged_one_is_still_read(self):
        self.enroll('parked')
        [key] = self.offered()
        self.deliver(key, 'accepted')
        self.service.state['wake_enrollments']['damaged'] = {}
        answer = self.project_attention()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([key], [item['id'] for item in answer.data.get('wake_receipts', [])], answer.data)
        self.assertIs(False, answer.data['complete'], answer.data)
        self.assertTrue(answer.data.get('wake_error'), answer.data)

    def test_damage_that_appears_during_the_read_is_reported(self):
        self.enroll('parked')
        original = self.backend.deadline_snapshot

        sound = self.service.state['wake_enrollments']
        for more in ({}, {'complete': False}):      # nothing is reconciled beside the second, so no other look sees it
            with self.subTest(more=more):
                self.service.state['wake_enrollments'] = sound

                def damaging(*args, **options):
                    view = original(*args, **options)
                    self.service.state['wake_enrollments'] = 'x'
                    return dict(view, **more)

                with mock.patch.object(self.backend, 'deadline_snapshot', side_effect=damaging):
                    answer = self.project_attention()
                self.assertEqual(200, answer.status, answer.data)
                self.assertIs(False, answer.data['complete'], answer.data)
                self.assertTrue(answer.data.get('wake_error'), answer.data)

    def test_owned_bindings_skip_what_is_damaged(self):
        def owned(block):
            service = SimpleNamespace(state={'wake_enrollments': block}, wake_transport_enabled=lambda kind: True,
                                      wake_recipient_live=lambda entry: True, _is_person_session=lambda who: True)
            handler, context = SimpleNamespace(service=service), SimpleNamespace(
                principal=SimpleNamespace(user_id='o'))
            try:
                return http_service.ApiHandler._owned_wake_bindings(handler, context, 'p')
            except Exception as error:
                self.fail('%r raised %r' % (block, error))

        for damage in self.BLOCKS:
            with self.subTest(damage=damage):
                self.assertEqual({}, owned(damage))
                if isinstance(damage, dict):
                    self.assertEqual({'a': self.SOUND}, owned(dict(damage, **{self.KEY: self.SOUND})))


class AcceptedWakeClearsTheMark(FollowUpCase):
    """O-R665-62, with the inbox transport off as it ships."""

    def setUp(self):
        super().setUp()
        self.service.inbox_wakes_enabled = False
        self.wait(self.actor)
        self.assertEqual(MARK, self.mark())

    def mark(self):
        [row] = self.rows_for(self.owed(self.carl))
        return row.get('undelivered')

    def marks(self):
        return list(self.service.state['wake_undelivered'].values())

    def test_the_mark_goes_with_the_accepted_receipt_and_not_before(self):
        self.enroll('parked')
        key = self.owed_offer()
        self.deliver(key, 'busy')
        self.assertEqual([MARK], self.marks())
        self.later(15)
        self.assertEqual(key, self.owed_offer())
        self.deliver(key, 'accepted')
        self.assertEqual([], self.marks())
        self.assertIsNone(self.mark())

    def test_a_mark_left_by_an_earlier_kit_goes_at_the_next_owed_read(self):
        left = dict(self.service.state['wake_undelivered'])
        self.enroll('parked')
        self.deliver(self.owed_offer(), 'accepted')
        self.service.state['wake_undelivered'] = left
        self.assertIsNone(self.mark())
        self.assertEqual([], self.marks())


class AttemptedWakeKeepsItsRetryTime(FollowUpCase):
    """bhyw item 2 and A-P1OO-01: an attempted, not accepted, ordinary wake."""

    def attempt(self, result='busy'):
        self.enroll('parked')
        [key] = self.offered()
        self.deliver(key, result)
        return key

    def test_a_busy_wake_keeps_its_row_through_the_inbox_and_its_retry_time_after_it(self):
        key = self.attempt()
        before = dict(self.the_row())
        self.assertEqual(('pending', 1, self.clock[0] + 15),
                         (before['state'], before['attempts'], before['eligible_at']))
        self.enroll('inbox')
        self.assertEqual([], self.offered())
        self.attention()
        self.assertEqual(before, self.the_row())
        self.assertEqual(409, self.step(key, 'claim').status)
        self.enroll('parked')
        self.later(14)
        self.assertEqual([], self.offered())
        self.later(1)
        self.assertEqual([key], self.offered())
        # The attempts made before the switch still count towards the limit of three.
        self.deliver(key, 'busy')
        self.assertEqual((2, self.clock[0] + 30), (self.the_row()['attempts'], self.the_row()['eligible_at']))

    def test_a_stay_longer_than_a_day_does_not_restart_the_attempts(self):
        key = self.attempt()
        self.enroll('inbox')
        self.feed()
        self.later(DAY + 60)
        self.feed()
        self.enroll('parked')
        self.assertEqual([key], self.offered())
        self.assertEqual(1, self.the_row()['attempts'])

    def test_the_kept_row_costs_the_inbox_no_poll_and_no_place_at_the_limit(self):
        key = self.attempt()
        self.enroll('inbox')
        self.assertEqual(300, self.feed()['poll_after'])
        self.assertEqual((key, 'pending'), (self.the_row()['id'], self.the_row()['state']))
        # The assignment stays the current move while its assignee's own wait crosses the threshold.
        [ordinary] = self.backend.wake_snapshot(
            self.project, datetime.fromtimestamp(self.clock[0], timezone.utc))['items']
        self.wait(self.actor)
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [ordinary], 'complete': True}), \
             mock.patch.object(wake_delivery, 'MAX_REQUESTS', 1):
            self.owed_offer()
        self.assertEqual('pending', self.service.state['wake_requests'][key]['state'])

    def in_flight(self):
        """A wake begun on parked whose recipient then moves to the inbox before the carrier answers."""
        self.service.state['wake_requests'] = {}
        self.service.state['wake_retired_requests'] = {}
        self.enroll('parked')
        [key] = self.offered()
        lease = self.step(key, 'claim').data['lease']
        self.assertEqual(200, self.step(key, 'begin', lease=lease).status)
        self.enroll('inbox')
        self.feed()
        return key, lease

    def test_a_wake_in_flight_at_the_switch_with_no_answer_ends_as_unknown(self):
        self.in_flight()
        self.later(wake_delivery.LEASE_SECONDS)
        self.feed()
        self.assertEqual(('failed', 'delivery-outcome-unknown'), (self.the_row()['state'], self.the_row().get('issue')))
        self.later(DAY + 60)
        self.enroll('parked')
        self.assertEqual([], self.offered())

    def test_a_wake_in_flight_answered_not_delivered_keeps_its_retry_time(self):
        for result in ('busy', 'unavailable'):
            with self.subTest(result=result):
                key, lease = self.in_flight()
                self.assertEqual(200, self.step(key, 'outcome', lease=lease, result=result).status)
                self.assertEqual(('pending', 1, self.clock[0] + 15),
                                 tuple(self.the_row()[field] for field in ('state', 'attempts', 'eligible_at')))
                self.assertEqual([], self.offered())
                self.enroll('parked')
                self.later(14)
                self.assertEqual([], self.offered())
                self.later(1)
                self.assertEqual([key], self.offered())

    def test_a_wake_in_flight_answered_accepted_is_a_delivered_one(self):
        key, lease = self.in_flight()
        # The wake went out on the earlier transport, which cannot append. Only its own lease can answer.
        self.assertEqual(422, self.step(key, 'outcome', lease=lease, result='appended').status)
        self.assertEqual(409, self.step(key, 'outcome', lease='0' * 32, result='accepted').status)
        self.assertEqual('sending', self.the_row()['state'])
        self.assertEqual(200, self.step(key, 'outcome', lease=lease, result='accepted').status)
        self.assertEqual('accepted', self.the_row()['state'])
        self.later(DAY + 60)
        self.feed()
        self.enroll('parked')
        self.assertEqual([], self.offered())

    def test_a_kept_wake_takes_no_new_attempt_on_the_inbox(self):
        self.enroll('parked')
        [key] = self.offered()
        self.deliver(key, 'busy')
        self.later(15)
        lease = self.step(key, 'claim').data['lease']
        self.enroll('inbox')
        self.assertEqual(409, self.step(key, 'begin', lease=lease).status)
        self.assertEqual(409, self.step(key, 'outcome', lease=lease, result='accepted').status)
        self.assertEqual(1, self.the_row()['attempts'])

    def test_a_row_ends_when_its_move_ends_during_the_stay(self):
        move = {'project': 'p', 'recipient': 'a', 'task': 'p-1', 'source': 's', 'reason': 'assignment'}
        bindings = {'a': {'kind': 'inbox'}}

        def stay(state, now, moves):
            queue = wake_delivery.Queue(state, now)
            queue.withdraw_unbound({('p', 'a')})
            shown = http_service.ApiHandler._inbox_wake_candidates(queue, 'p', bindings, moves)
            self.assertEqual([], queue.observe('p', {'a'}, shown))
            return [row['state'] for row in queue.rows.values()], len(queue.retired)

        for result, kept in (('busy', 'pending'), ('accepted', 'accepted')):
            with self.subTest(result=result):
                state = {}
                queue = wake_delivery.Queue(state, 0)
                [offer] = queue.observe('p', {'a'}, [move])
                lease = queue.claim(offer['id'], 'c')
                self.assertTrue(queue.begin(offer['id'], 'c', lease))
                self.assertTrue(queue.result(offer['id'], 'c', lease, result))
                self.assertEqual(([kept], 0), stay(state, 1, [move]))
                self.assertEqual((['withdrawn'], 0), stay(copy.deepcopy(state), 2, []))
                if result == 'accepted':
                    self.assertEqual(([], 1), stay(state, DAY, [move]))
                    self.assertEqual(([], 0), stay(state, DAY + 1, []))


class DeliveredWakeIsNotRepeated(FollowUpCase):
    """bhyw item 3: a delivered ordinary wake is not offered again for the same move."""

    def delivered(self, result='accepted'):
        self.enroll('parked')
        [key] = self.offered()
        self.deliver(key, result)
        self.assertEqual([], self.offered())

    def test_not_after_a_day_on_the_inbox(self):
        self.delivered()
        self.enroll('inbox')
        self.feed()
        self.later(DAY + 60)
        self.feed()
        self.attention()
        self.enroll('parked')
        self.assertEqual([], self.offered())

    def test_not_a_day_after_a_short_stay(self):
        self.delivered()
        self.enroll('inbox')
        self.feed()
        self.enroll('parked')
        self.assertEqual([], self.offered())
        self.later(DAY + 60)
        self.assertEqual([], self.offered())

    def test_not_when_the_receipt_had_aged_out_before_the_stay(self):
        for name, read in (('feed', self.feed), ('attention', self.attention)):
            with self.subTest(read=name):
                self.service.state['wake_requests'] = {}
                self.service.state['wake_retired_requests'] = {}
                self.delivered()
                self.later(DAY + 60)
                self.assertEqual([], self.offered())
                self.assertEqual([], self.stored())
                self.enroll('inbox')
                read()
                self.enroll('parked')
                self.assertEqual([], self.offered())

    def test_nor_is_one_whose_delivery_failed_or_is_unknown(self):
        for result in ('unknown', 'inactive'):
            with self.subTest(result=result):
                self.service.state['wake_requests'] = {}
                self.service.state['wake_retired_requests'] = {}
                self.delivered(result)
                self.enroll('inbox')
                self.feed()
                self.later(DAY + 60)
                self.feed()
                self.enroll('parked')
                self.assertEqual([], self.offered())


class DeliveredOverdueAndNoteWakes(unittest.TestCase):
    """bhyw item 3 for the other ordinary wakes: an overdue one, and a coordinator note."""
    NOW = 1_800_000_000
    TASK = {'project': 'p', 'recipient': 'a', 'task': 'p-1', 'source': 's', 'reason': 'delivery',
            'due_at': '2027-01-15T07:00:00Z'}
    NOTE = {'project': 'p', 'recipient': 'a', 'note': 'n-1', 'source': 'n-1', 'reason': 'note', 'due_at': None}

    def test_not_repeated_after_a_day_on_the_inbox(self):
        for move, reasons in ((self.TASK, ['delivery', 'overdue']), (self.NOTE, ['note'])):
            state = {}

            def read(hours, kind):
                queue = wake_delivery.Queue(state, self.NOW + 3600 * hours)
                queue.withdraw_unbound({('p', 'a')})
                shown = http_service.ApiHandler._inbox_wake_candidates(queue, 'p', {'a': {'kind': kind}}, [move])
                return queue, queue.observe('p', {'a'}, shown)

            with self.subTest(reasons=reasons):
                queue, offers = read(0, 'parked')
                self.assertEqual(reasons, sorted(offer['reason'] for offer in offers))
                for offer in offers:
                    lease = queue.claim(offer['id'], 'c')
                    self.assertTrue(queue.begin(offer['id'], 'c', lease))
                    self.assertTrue(queue.result(offer['id'], 'c', lease, 'accepted'))
                for hours in (1, 26, 27):
                    self.assertEqual([], read(hours, 'inbox')[1])
                self.assertEqual([], [offer['reason'] for offer in read(28, 'parked')[1]])


class PollRates(FollowUpCase):
    """bhyw item 4, A-P1OO-02 and A-P1OO-03. The behaviour was right: each test pins a surviving mutant."""

    def test_a_gap_keeps_a_desktop_carrier_on_the_fast_poll(self):
        self.service.desktop_wakes_enabled = True
        self.enroll('desktop')
        self.deliver(self.offered()[0], 'accepted')
        feed = self.feed()
        self.assertEqual(([], [self.task]), (feed['items'], [gap['task'] for gap in feed['owed_gaps']]))
        self.assertEqual(15, feed['poll_after'])

    def test_a_wait_with_an_unreadable_start_keeps_the_inbox_on_the_fast_poll(self):
        self.enroll('inbox')
        self.assertEqual(300, self.feed()['poll_after'])
        self.wait(self.actor)
        original = self.backend.owed_for_wake
        for since in ('not a time', None):
            def unreadable(*args, **options):
                view = original(*args, **options)
                [row] = view['items']
                self.assertEqual('wait', row['owed_by'])
                row.update(since=since, age_seconds=None, source=None)
                return view

            with self.subTest(since=since), \
                 mock.patch.object(self.backend, 'owed_for_wake', side_effect=unreadable):
                feed = self.feed()
                self.assertEqual(([], [self.task]), (feed['items'], [gap['task'] for gap in feed['owed_gaps']]))
                self.assertEqual(15, feed['poll_after'])

    def test_only_a_named_move_with_no_source_and_no_start_is_not_worth_polling(self):
        queue = wake_delivery.Queue({}, 0)
        gap = {'task': 'p-1', 'reason': 'unknown-age', 'recipient': 'a'}
        for owed_by, source, since, worth in (
                ('named_move', None, None, []), ('wait', None, None, [gap]), ('waiting_on_actor', None, None, [gap]),
                ('named_move', 'record-1', None, [gap]), ('named_move', None, 'not a time', [gap])):
            entry = {'task': 'p-1', 'owed_by': owed_by, 'source': source, 'since': since, 'age_seconds': None}
            with self.subTest(owed_by=owed_by, source=source, since=since):
                self.assertEqual(worth, http_service.ApiHandler._gaps_worth_polling(
                    queue, 'p', {'a': {'kind': 'inbox'}}, [gap], {'a': [entry]}))


class InheritedTestsRunOnce(unittest.TestCase):
    """.665 item 05: the .664 tests run in their own module only."""

    def test_the_endpoint_scope_class_holds_only_its_own_test(self):
        self.assertEqual(['test_display_reads_do_not_restart_a_carrier_crossing'],
                         unittest.defaultTestLoader.getTestCaseNames(r4.EndpointScopeConsistency))


if __name__ == '__main__':
    unittest.main()
