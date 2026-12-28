"""kittrial-3czk: a damaged ``wake_enrollments`` block on every route and reader, not only on attention.

Two people hold a parked enrollment and one offered wake each: carl, who calls, and olive. Each cell of the table puts
one damage into the stored state, makes one request as carl or his carrier, and compares the stored block and the
stored requests, in memory and in the file, before and after.
"""
import collections
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import http_auth
import http_authority
import http_service
import test_inbox_switch_on_p1oo as p1oo
import test_owed_r2_664 as native
import test_wake_followups as followups
import wake_delivery
import work
from http_client import HttpApiError
from tools import wake_carrier

endpoint = native.endpoint     # None on Windows, where the class that uses it is skipped with its parent
DAY = wake_delivery.RECEIPT_RETENTION_SECONDS
ERROR = 'Wake enrollment store is damaged'
REQUESTS = ('wake_requests', 'wake_retired_requests')
ALL = wake_delivery.STORE_FIELDS + ('wake_ended_enrollments',)
ABSENT = object()


class DamagedStore(followups.FollowUpCase):
    def setUp(self):
        super().setUp()
        self.enroll('parked')
        [self.wake] = self.offered()
        self.her_task = self.create_task(self.olive, self.project, 'Second task').data['id']
        self.claim(self.olive, self.her_task)
        made = self.request('POST', '/v1/agents', {'name': 'OliveCarrier', 'working_directory': '/tmp/3czk',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        self.her_carrier, self.her_secret = made.data['agent']['id'], made.data['credential']['secret']
        answer = self.request('PUT', self.base + '/enrollment', {
            'recipient': self.ids['olive'], 'carrier': self.her_carrier, 'kind': 'parked'}, token=self.olive)
        self.assertEqual(200, answer.status, answer.data)
        [self.her_wake] = [item['id'] for item in self.read(self.her_secret).data['items']]
        self.own_key, self.her_key = (wake_delivery.identity(self.project, self.ids[name], 'enrollment', None,
                                                             'recipient') for name in ('carl', 'olive'))
        self.healthy_owed = self.owed(self.carl)
        self.assertNotIn('wake_error', self.healthy_owed.data)
        self.sound = copy.deepcopy(self.service.state)

    def damages(self):
        """name, stored block, whether carl's own enrollment can still be read."""
        both = self.sound['wake_enrollments']
        self.assertEqual({self.own_key, self.her_key}, set(both))
        own = both[self.own_key]
        no_uid = dict(own, kind='inbox')
        return [(repr(block), block, False) for block in ([1], 'x', 5, [], '', 0, None)] + [
            ('own entry {}', {self.own_key: {}}, False),
            ('own entry 5', {self.own_key: 5}, False),
            ('own inbox entry without unix_uid', {self.own_key: no_uid}, False),
            ('own entry {} beside a sound one of another owner', dict(both, **{self.own_key: {}}), False),
            ("another owner's entry {} beside the own sound one", dict(both, **{self.her_key: {}}), True),
            ('two entries for the own agent', dict(both, second=own), True),
            ('own entry under a wrong key', {'wrong': own}, False),
            ("own entry under the other's key", {self.her_key: own}, False),
            ('own entry of a kind that is none', {self.own_key: dict(own, kind='parkd')}, False)] + [
            ('own inbox entry with unix_uid %r' % uid, {self.own_key: dict(no_uid, unix_uid=uid)}, False)
            for uid in (0, -1, 10**100, True)] + [
            ('own entry with an empty ' + field, {self.own_key: dict(own, **{field: ''})}, False)
            for field in ('project', 'recipient', 'carrier', 'owner', 'kind')]

    def restore(self, state=None):
        self.service.state.clear()
        self.service.state.update(copy.deepcopy(state or self.sound))
        self.service._idle_wake_feeds.clear()
        self.service.store.save()

    def damage(self, block):
        if block is ABSENT:
            self.service.state.pop('wake_enrollments', None)
        else:
            self.service.state['wake_enrollments'] = copy.deepcopy(block)
        self.service.store.save()

    def saved(self, fields):
        """The fields in memory and in the file, the file after a save of whatever memory holds."""
        live = {field: copy.deepcopy(self.service.state.get(field, 'absent')) for field in fields}
        self.service.store.save()
        with open(self.service.store.path, encoding='utf-8') as handle:
            stored = json.load(handle)
        self.assertEqual(live, {field: stored.get(field, 'absent') for field in fields})
        return live

    def cells(self, check, state=None):
        """Run ``check`` once for each damage, each time from the same stored state."""
        for name, block, readable in self.damages():
            with self.subTest(damage=name):
                self.restore(state)
                self.damage(block)
                check(block, readable)
                kept = self.saved(('wake_enrollments',))['wake_enrollments']
                self.assertEqual((type(block), block), (type(kept), kept))

    def read(self, secret=None, query=''):
        return self.request('GET', self.base + query, token=secret or self.secret)

    def put(self, kind='parked', token=None, **changes):
        binding = {'recipient': self.actor, 'carrier': self.carrier_id, 'kind': kind}
        if kind == 'inbox':
            binding['unix_uid'] = 1234
        return self.request('PUT', self.base + '/enrollment', dict(binding, **changes), token=token or self.carl)

    def leased(self, key=None, secret=None):
        """Claim a wake, by assertion. The lease."""
        answer = self.request('POST', '%s/%s/claim' % (self.base, key or self.wake), {}, token=secret or self.secret)
        self.assertEqual(200, answer.status, answer.data)
        return answer.data['lease']

    @staticmethod
    def refusal(answer):
        """The status, code and message of an answer; code and message are None when it is no refusal."""
        error = answer.data.get('error') if isinstance(answer.data, dict) else None
        error = error if isinstance(error, dict) else {}
        return answer.status, error.get('code'), error.get('message')

    def assert_incomplete(self, answer):
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(False, answer.data['complete'], answer.data)
        self.assertEqual(ERROR, answer.data.get('wake_error'), answer.data)


class DamageTable(DamagedStore):
    def test_the_carrier_feed_serves_what_it_can_read_and_says_incomplete(self):
        def check(block, readable):
            before = self.saved(REQUESTS)
            answer = self.read()
            self.assert_incomplete(answer)
            self.assertEqual([self.wake] if readable else [], [item['id'] for item in answer.data['items']])
            self.assertEqual(before, self.saved(REQUESTS))

        self.cells(check)

    def test_the_enrollment_write_refuses_and_changes_nothing(self):
        for kind in ('parked', 'inbox', 'off'):
            def check(block, readable):
                before = self.saved(ALL)
                answer = self.put(kind)
                status, code, message = self.refusal(answer)
                self.assertEqual((503, 'unavailable'), (status, code), answer.data)
                self.assertTrue(message.startswith(ERROR), message)
                self.assertNotIn('. ', message)
                self.assertEqual(before, self.saved(ALL))

            self.cells(check)

    def test_owed_names_the_error_and_still_shows_the_items(self):
        self.assertEqual([self.task], [item['task'] for item in self.healthy_owed.data['items']])
        def check(block, readable):
            before = self.saved(ALL)
            answer = self.owed(self.carl)
            self.assert_incomplete(answer)
            self.assertEqual(self.healthy_owed.data['items'], answer.data['items'])
            self.assertEqual(before, self.saved(ALL))

        self.cells(check)

    def step_cells(self, step, prepare, payload, expected):
        lease = prepare()
        prepared = copy.deepcopy(self.service.state)
        def check(block, readable):
            before = self.saved(REQUESTS)
            answer = self.step(self.wake, step, **payload(lease))
            after = self.saved(REQUESTS)
            if readable:
                self.assertEqual(200, answer.status, answer.data)
                self.assertEqual(expected, after['wake_requests'][self.wake]['state'])
                before['wake_requests'].pop(self.wake)
                after['wake_requests'].pop(self.wake)
            else:
                # Not 404: that would say the request is gone, and tools/wake_carrier.py would stop or drop its receipt.
                self.assertEqual((503, 'unavailable', ERROR), self.refusal(answer), answer.data)
            self.assertEqual(before, after)

        self.cells(check, prepared)

    def claimed(self):
        return self.leased()

    def begun(self):
        lease = self.claimed()
        self.assertEqual(200, self.step(self.wake, 'begin', lease=lease).status)
        return lease

    def test_claim(self):
        self.step_cells('claim', lambda: None, lambda lease: {}, 'claimed')

    def test_begin(self):
        self.step_cells('begin', self.claimed, lambda lease: {'lease': lease}, 'sending')

    def test_outcome(self):
        self.step_cells('outcome', self.begun, lambda lease: {'lease': lease, 'result': 'accepted'}, 'accepted')

    def test_a_step_tells_nothing_about_requests_of_others(self):
        payloads = {'claim': {}, 'begin': {'lease': '0' * 32}, 'outcome': {'lease': '0' * 32, 'result': 'accepted'}}

        def check(block, readable):
            before = self.saved(ALL)
            for step, payload in payloads.items():
                answers = [self.step(key, step, **payload) for key in (self.her_wake, 'wake-' + '0' * 64)]
                self.assertEqual([(503, 'unavailable', ERROR)] * 2, [self.refusal(answer) for answer in answers])
                hers, missing = ({name: value for name, value in answer.data['error'].items() if name != 'request_id'}
                                 for answer in answers)
                self.assertEqual(hers, missing)
            self.assertEqual(before, self.saved(ALL))

        self.cells(check)

    def test_the_own_wake_goes_all_the_way_beside_the_damage_of_another(self):
        for damage in ({}, 5, dict(self.sound['wake_enrollments'][self.her_key], kind='inbox')):
            with self.subTest(damage=damage):
                self.restore()
                self.damage(dict(self.sound['wake_enrollments'], **{self.her_key: damage}))
                lease = self.leased()
                self.assertEqual(200, self.step(self.wake, 'begin', lease=lease).status)
                self.assertEqual(200, self.step(self.wake, 'outcome', lease=lease, result='accepted').status)
                self.assertEqual('accepted', self.service.state['wake_requests'][self.wake]['state'])
                self.assertEqual('pending', self.service.state['wake_requests'][self.her_wake]['state'])


class NothingIsLost(DamagedStore):
    """Rules 1 and 2 where one request does more than the table's single read."""

    def beside(self):
        return dict(self.sound['wake_enrollments'], **{self.her_key: {}})

    def test_her_wake_is_offered_again_once_the_store_is_repaired(self):
        self.damage(self.beside())
        for _ in range(2):
            self.assert_incomplete(self.read())
            self.assertEqual('pending', self.service.state['wake_requests'][self.her_wake]['state'])
        self.damage(self.sound['wake_enrollments'])
        self.assertEqual([self.her_wake], [item['id'] for item in self.read(self.her_secret).data['items']])

    def test_her_delivered_wake_is_not_repeated_after_a_day_of_damage(self):
        path = '%s/%s/' % (self.base, self.her_wake)
        lease = self.leased(self.her_wake, self.her_secret)
        self.request('POST', path + 'begin', {'lease': lease}, token=self.her_secret)
        done = self.request('POST', path + 'outcome', {'lease': lease, 'result': 'accepted'}, token=self.her_secret)
        self.assertEqual(200, done.status, done.data)
        self.damage(self.beside())
        before = self.saved(('wake_heartbeats',))['wake_heartbeats']
        self.later(DAY + 60)
        self.assert_incomplete(self.read())
        beat = wake_delivery.identity(self.project, self.ids['olive'], 'heartbeat', None, 'carrier')
        self.assertEqual(before[beat], self.service.state['wake_heartbeats'].get(beat))
        self.damage(self.sound['wake_enrollments'])
        self.assertEqual([], self.read(self.her_secret).data['items'])

    def test_an_outcome_owed_through_the_damage_counts_only_within_its_lease(self):
        for wait, status, state in ((wake_delivery.LEASE_SECONDS - 1, 200, 'pending'),
                                    (wake_delivery.LEASE_SECONDS, 409, 'failed')):
            with self.subTest(wait=wait):
                self.restore()
                lease = self.leased()
                self.assertEqual(200, self.step(self.wake, 'begin', lease=lease).status)
                self.damage([1])
                receipt = {'lease': lease, 'result': 'busy'}
                self.assertEqual(503, self.step(self.wake, 'outcome', **receipt).status)
                self.later(wait)
                self.damage(self.sound['wake_enrollments'])
                self.assertEqual(status, self.step(self.wake, 'outcome', **receipt).status)
                self.assertEqual(state, self.service.state['wake_requests'][self.wake]['state'])
                self.later(DAY + 60)
                self.assertEqual([self.wake] if state == 'pending' else [], self.offered())

    def test_a_sound_enrollment_that_is_not_live_is_kept_while_the_block_is_damaged(self):
        gone = dict(self.sound['wake_enrollments'][self.her_key], owner='nobody', recipient='nobody')
        key = wake_delivery.identity(self.project, 'nobody', 'enrollment', None, 'recipient')
        block = dict(self.beside(), **{key: gone})
        self.damage(block)
        self.assert_incomplete(self.read())
        self.assertEqual(block, self.saved(('wake_enrollments',))['wake_enrollments'])

    def during(self, first, then):
        """The feed when the stored block changes while the project is read outside the lock."""
        self.damage(first)
        original = self.backend.wake_snapshot

        def changing(*args, **options):
            view = original(*args, **options)
            self.damage(then)
            return view

        with mock.patch.object(self.backend, 'wake_snapshot', side_effect=changing):
            answer = self.read()
        self.assertEqual(then, self.saved(('wake_enrollments',))['wake_enrollments'])
        return answer

    def test_damage_that_appears_during_the_read(self):
        before = self.saved(REQUESTS)
        self.assert_incomplete(self.during(self.sound['wake_enrollments'], self.beside()))
        self.assertEqual(before, self.saved(REQUESTS))
        self.assert_incomplete(self.during(self.sound['wake_enrollments'], [1]))
        self.assertEqual(before, self.saved(REQUESTS))

    def test_damage_that_is_repaired_during_the_read(self):
        self.assert_incomplete(self.during(self.beside(), self.sound['wake_enrollments']))

    def test_a_block_repaired_during_the_read_is_not_yet_written_or_judged(self):
        """Its entry that is not live stays, and so does the request whose enrollment is gone, until the next read."""
        key = wake_delivery.identity(self.project, 'nobody', 'enrollment', None, 'recipient')
        gone = dict(self.sound['wake_enrollments'][self.her_key], owner='nobody', recipient='nobody')
        then = {self.own_key: self.sound['wake_enrollments'][self.own_key], key: gone}
        before = self.saved(REQUESTS)
        self.assert_incomplete(self.during(self.beside(), then))
        self.assertEqual(before, self.saved(REQUESTS))
        self.assertIs(True, self.read().data['complete'])
        self.assertEqual([self.own_key], list(self.saved(('wake_enrollments',))['wake_enrollments']))
        self.assertEqual('withdrawn', self.service.state['wake_requests'][self.her_wake]['state'])

    def test_a_step_during_which_the_own_entry_is_damaged_says_so(self):
        lease = None
        for step in ('claim', 'begin', 'outcome'):
            payload = {'claim': {}, 'begin': {'lease': lease}, 'outcome': {'lease': lease, 'result': 'accepted'}}[step]
            with self.subTest(step=step):
                self.damage(self.sound['wake_enrollments'])
                before = self.saved(REQUESTS)
                original = self.backend.wake_snapshot

                def changing(*args, **options):
                    view = original(*args, **options)
                    self.damage(dict(self.sound['wake_enrollments'], **{self.own_key: {}}))
                    return view
                with mock.patch.object(self.backend, 'wake_snapshot', side_effect=changing):
                    answer = self.step(self.wake, step, **payload)
                self.assertEqual((503, 'unavailable', ERROR), self.refusal(answer), answer.data)
                self.assertEqual(before, self.saved(REQUESTS))
            self.damage(self.sound['wake_enrollments'])
            answer = self.step(self.wake, step, **payload)
            self.assertEqual(200, answer.status, answer.data)
            lease = answer.data.get('lease', lease)

    def test_the_reused_idle_reply_is_not_given_while_damaged(self):
        empty = {'items': [], 'complete': True}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value=empty) as snapshot, \
             mock.patch.object(self.backend, 'owed_for_wake', return_value=empty):
            first = self.feed()
            query = '?since=' + first['cursor']
            calls = snapshot.call_count
            self.assertIs(True, self.read(query=query).data['complete'])
            self.assertEqual(calls, snapshot.call_count, 'the idle reply is reused')
            self.damage(self.beside())
            self.assert_incomplete(self.read(query=query))

    def test_an_owed_read_does_not_say_there_is_no_carrier(self):
        self.wait(self.actor)
        self.restore(dict(copy.deepcopy(self.service.state), wake_undelivered={}))
        prepared = copy.deepcopy(self.service.state)
        def check(block, readable):
            answer = self.owed(self.carl)
            [row] = self.rows_for(answer)
            self.assertNotIn('undelivered', row)
            self.assertEqual({}, self.service.state['wake_undelivered'])

        self.cells(check, prepared)

    def test_attention_does_not_say_there_is_no_carrier(self):
        self.wait(self.actor)
        self.restore(dict(copy.deepcopy(self.service.state), wake_undelivered={}))
        prepared = copy.deepcopy(self.service.state)
        def check(block, readable):
            answer = self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.carl)
            self.assert_incomplete(answer)
            self.assertEqual({}, self.service.state['wake_undelivered'])

        self.cells(check, prepared)


    def test_attention_reports_damage_that_comes_during_the_read_to_everyone(self):
        """Also to a reader of the whole program, and to one who has no wakes."""
        original = self.backend.deadline_snapshot
        for name, query, token in (('own wakes', '', self.carl), ('no wakes', '', self.vera),
                                   ('the program', '?scope=program', self.olive)):
            for block in ([1], self.beside()):
                with self.subTest(reader=name, block=block):
                    self.restore()
                    path = '/v1/projects/%s/attention%s' % (self.project, query)
                    healthy = self.request('GET', path, token=token)
                    self.assertEqual((200, True), (healthy.status, healthy.data['complete']), healthy.data)

                    def damaging(*args, **options):
                        view = original(*args, **options)
                        self.damage(block)
                        return view
                    with mock.patch.object(self.backend, 'deadline_snapshot', side_effect=damaging):
                        answer = self.request('GET', path, token=token)
                    self.assert_incomplete(answer)
                    self.assertEqual(healthy.data['items'], answer.data['items'])

    def reads(self):
        return (('owed', lambda: self.owed(self.carl)),
                ('attention', lambda: self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.carl)))

    def test_owed_and_attention_change_no_mark_and_no_crossing_already_there(self):
        self.wait(self.actor)
        self.owed(self.carl)
        [crossing] = self.service.state['wake_owed_crossings'].values()
        self.assertTrue(crossing['active'])
        # On a sound store the next read ends the crossing, whose wait is over, and clears both marks.
        self.backend.state['tasks'][self.task]['comments'] = []
        self.backend.state['tasks'][self.task]['status'] = 'closed'
        self.service.state['wake_undelivered'] = {
            json.dumps([self.project, self.actor, task], separators=(',', ':')): followups.MARK
            for task in (self.task, 'gone-1')}
        prepared = copy.deepcopy(self.service.state)
        for name, read in self.reads():
            def check(block, readable):
                # The own readable wake ends with its closed task, as ever. That is no matter of an enrollment.
                fields = ('wake_undelivered', 'wake_owed_crossings') if readable else ALL
                before = self.saved(fields)
                self.assertEqual(ERROR, read().data.get('wake_error'))
                self.assertEqual(before, self.saved(fields))

            with self.subTest(read=name):
                self.cells(check, prepared)
                self.restore(prepared)
                self.assertNotIn('wake_error', read().data)
                self.assertEqual({}, self.service.state['wake_undelivered'])
                [crossing] = self.service.state['wake_owed_crossings'].values()
                self.assertFalse(crossing['active'])

    def test_the_first_read_after_the_repair_records_the_crossing(self):
        self.wait(self.actor)
        prepared = copy.deepcopy(self.service.state)
        self.assertEqual({}, prepared.get('wake_owed_crossings', {}))
        for name, read in self.reads():
            def check(block, readable):
                self.assertEqual(ERROR, read().data.get('wake_error'))
                self.assertEqual({}, self.service.state.get('wake_owed_crossings', {}))
                self.service.state['wake_enrollments'] = copy.deepcopy(self.sound['wake_enrollments'])
                self.service.store.save()
                self.assertNotIn('wake_error', read().data)
                [crossing] = self.service.state['wake_owed_crossings'].values()
                self.assertEqual((self.actor, self.task, True),
                                 (crossing['recipient'], crossing['task'], crossing['active']))
                self.damage(block)          # what ``cells`` compares at its end

            with self.subTest(read=name):
                self.cells(check, prepared)


class OwedIsIncomplete(DamagedStore):
    """``GET /v1/me/owed`` never says ``complete: true`` when damage was seen at any time of the read."""

    def setUp(self):
        super().setUp()
        self.assertIs(True, self.healthy_owed.data['complete'])
        sound = self.sound['wake_enrollments']
        self.blocks = ([1], dict(sound, **{self.her_key: {}}), dict(sound, **{self.own_key: {}}))

    def changing(self, owner, name, block, before=False):
        """Put ``block`` into the store when ``owner.name`` is called, once it has answered or before."""
        original = getattr(owner, name)

        def change(*args, **options):
            if before:
                self.damage(block)
            view = original(*args, **options)
            if not before:
                self.damage(block)
            return view
        return mock.patch.object(owner, name, side_effect=change)

    def assert_still_owed(self, answer, before):
        self.assert_incomplete(answer)
        self.assertEqual(self.healthy_owed.data['items'], answer.data['items'])
        self.assertEqual(before, self.saved(ALL))

    def test_damage_that_comes_during_the_read(self):
        for block in self.blocks:
            for owner, name in ((self.backend, 'owed_snapshot'), (work, 'owed_sort_key')):
                with self.subTest(block=block, during=name):
                    self.restore()
                    before = self.saved(ALL)
                    with self.changing(owner, name, block):
                        answer = self.owed(self.carl)
                    self.assert_still_owed(answer, before)
                    self.assertEqual(block, self.saved(('wake_enrollments',))['wake_enrollments'])

    def test_damage_that_goes_during_the_read(self):
        sound = self.sound['wake_enrollments']
        for block in self.blocks:
            with self.subTest(block=block):
                self.restore()
                self.damage(block)
                with self.changing(self.backend, 'waiting_read', sound):
                    answer = self.owed(self.carl)
                self.assert_incomplete(answer)
                self.assertEqual(self.healthy_owed.data['items'], answer.data['items'])
                self.assertEqual(sound, self.saved(('wake_enrollments',))['wake_enrollments'])
                self.assertIs(True, self.owed(self.carl).data['complete'])

    def test_damage_that_comes_and_goes_during_the_read(self):
        for block in self.blocks:
            with self.subTest(block=block):
                self.restore()
                before = self.saved(ALL)
                with self.changing(self.backend, 'owed_snapshot', block), \
                     self.changing(work, 'owed_sort_key', self.sound['wake_enrollments'], before=True):
                    answer = self.owed(self.carl)
                self.assert_still_owed(answer, before)

    def test_the_second_page(self):
        second = self.create_task(self.carl, self.project, 'Third task').data['id']
        self.claim(self.carl, second)
        first = self.owed(self.carl, '?limit=1')
        self.assertEqual((200, True, 2), (first.status, first.data['complete'], first.data['total']), first.data)
        query = '?limit=1&cursor=' + first.data['next_cursor']
        healthy = self.owed(self.carl, query)
        self.assertEqual((True, 1), (healthy.data['complete'], len(healthy.data['items'])), healthy.data)
        self.assertNotEqual(first.data['items'], healthy.data['items'])
        for block in self.blocks:
            for name, page in (('?limit=1', first), (query, healthy)):
                with self.subTest(block=block, page=name):
                    self.damage(block)
                    answer = self.owed(self.carl, name)
                    self.assert_incomplete(answer)
                    self.assertEqual(page.data['items'], answer.data['items'])

    def test_a_reconciliation_that_is_not_possible_leaves_complete_as_it_is(self):
        incomplete = {'items': [], 'complete': False}
        for name, behaviour in (('it raises', {'side_effect': ValueError('x')}),
                                ('it is incomplete', {'return_value': incomplete})):
            with self.subTest(name):
                with mock.patch.object(self.backend, 'owed_for_wake', **behaviour):
                    answer = self.owed(self.carl)
                self.assertEqual((200, True, 'Owed reconciliation is unavailable'),
                                 (answer.status, answer.data['complete'], answer.data.get('wake_error')), answer.data)


class DamageStopsTheReconciliation(DamagedStore):
    """Once a read has seen damage it changes no wake field, also when the block is sound again a moment later.

    A mark and an active crossing of a task that is gone are planted. A sound and complete read clears the one and ends
    the other.
    """

    def setUp(self):
        super().setUp()
        sound = self.sound['wake_enrollments']
        self.blocks = ([1], dict(sound, **{self.her_key: {}}), dict(sound, **{self.own_key: {}}))
        self.plant(self.project)

    def plant(self, project):
        mark = json.dumps([project, self.actor, 'gone-1'], separators=(',', ':'))
        since = datetime.fromtimestamp(self.clock[0], tz=timezone.utc) - timedelta(hours=3)
        crossing = '%s:%s' % (json.dumps([project, self.actor], separators=(',', ':')),
                              json.dumps(['gone-1', ['source', 'planted']], separators=(',', ':')))
        self.service.state.setdefault('wake_undelivered', {})[mark] = followups.MARK
        self.service.state.setdefault('wake_owed_crossings', {})[crossing] = {
            'project': project, 'recipient': self.actor, 'task': 'gone-1', 'source': 'planted',
            'since': since.isoformat(), 'active': True, 'generation': 1, 'crossed_at': since.isoformat(),
            'observed_at': since.isoformat()}
        self.prepared = copy.deepcopy(self.service.state)

    def left(self, project):
        """What the planted mark and crossing of a project say: (True, True) as planted, (False, False) reconciled."""
        [active] = [row['active'] for row in self.service.state['wake_owed_crossings'].values()
                    if row['project'] == project and row['source'] == 'planted']
        marks = [json.loads(key)[0] for key in self.service.state['wake_undelivered']]
        return project in marks, active

    def attention(self):
        return self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.carl)

    def around(self, owner, name, block, when=lambda *args: True):
        """Damage from just before ``owner.name`` runs until it has ended, for the calls that ``when`` picks."""
        original = getattr(owner, name)

        def damaged(*args, **options):
            if not when(*args):
                return original(*args, **options)
            self.damage(block)
            try:
                return original(*args, **options)
            finally:
                self.damage(self.sound['wake_enrollments'])
        return mock.patch.object(owner, name, damaged)

    def repaired_after(self, name):
        original = getattr(self.backend, name)

        def repairing(*args, **options):
            view = original(*args, **options)
            self.damage(self.sound['wake_enrollments'])
            return view
        return mock.patch.object(self.backend, name, repairing)

    def reads(self):
        return (('owed', lambda: self.owed(self.carl)), ('attention', self.attention))

    def test_a_sound_read_changes_both(self):
        for name, read in self.reads():
            with self.subTest(read=name):
                self.restore(self.prepared)
                self.assertEqual((True, True), self.left(self.project))
                answer = read()
                self.assertEqual((200, True, None), (answer.status, answer.data['complete'],
                                                     answer.data.get('wake_error')), answer.data)
                self.assertEqual((False, False), self.left(self.project))

    def test_damage_at_the_first_look_that_is_repaired_during_the_read(self):
        for (name, read), during in zip(self.reads(), ('waiting_read', 'deadline_snapshot')):
            for block in self.blocks:
                with self.subTest(read=name, block=block):
                    self.restore(self.prepared)
                    # An ordinary wake is no matter of the owed set, so attention may still look at its moves.
                    fields = ALL if name == 'owed' else ('wake_undelivered', 'wake_owed_crossings')
                    before = self.saved(fields)
                    self.damage(block)
                    with self.repaired_after(during):
                        answer = read()
                    self.assert_incomplete(answer)
                    self.assertEqual(before, self.saved(fields))
                    self.assertEqual((True, True), self.left(self.project))

    def test_damage_only_around_the_lookup_of_the_binding(self):
        for name, read in self.reads():
            for block in self.blocks:
                with self.subTest(read=name, block=block):
                    self.restore(self.prepared)
                    before = self.saved(ALL)
                    with self.around(http_service.ApiHandler, '_canonical_owed_for_reconciliation', block):
                        answer = read()
                    self.assert_incomplete(answer)
                    self.assertEqual(before, self.saved(ALL))
                    self.assertEqual((True, True), self.left(self.project))
                    self.assertEqual(self.sound['wake_enrollments'], self.service.state['wake_enrollments'])

    def test_damage_after_the_lookup_that_is_gone_before_the_answer(self):
        """Seen beside the write in both reads; the lookup itself was sound."""
        original = self.backend.owed_for_wake
        for name, read in self.reads():
            for block in self.blocks:
                with self.subTest(read=name, block=block):
                    self.restore(self.prepared)
                    before = self.saved(ALL)

                    def damaging(*args, **options):
                        view = original(*args, **options)
                        self.damage(block)
                        return view
                    gone = (self.repaired_at_the_sort() if name == 'owed' else
                            self.repaired_after_the_reconciliation())
                    with mock.patch.object(self.backend, 'owed_for_wake', damaging), gone:
                        answer = read()
                    self.assertEqual(self.sound['wake_enrollments'], self.service.state['wake_enrollments'])
                    self.assert_incomplete(answer)
                    self.assertEqual(before, self.saved(ALL))

    def test_damage_beside_a_view_that_is_incomplete(self):
        """Nothing is reconciled then, and the owed read still sees the damage that is there beside the project."""
        for block in self.blocks:
            with self.subTest(block=block):
                self.restore(self.prepared)

                def damaging(*args, **options):
                    self.damage(block)
                    return {'items': [], 'complete': False}
                with mock.patch.object(self.backend, 'owed_for_wake', damaging), self.repaired_at_the_sort():
                    self.assert_incomplete(self.owed(self.carl))
                self.assertEqual((True, True), self.left(self.project))

    def repaired_at_the_sort(self):
        original = work.owed_sort_key

        def repairing(entry):
            self.damage(self.sound['wake_enrollments'])
            return original(entry)
        return mock.patch.object(work, 'owed_sort_key', repairing)

    def repaired_after_the_reconciliation(self):
        original = http_service.ApiHandler._reconcile_attention_owed

        def repairing(*args, **options):
            try:
                return original(*args, **options)
            finally:
                self.damage(self.sound['wake_enrollments'])
        return mock.patch.object(http_service.ApiHandler, '_reconcile_attention_owed', repairing)

    def test_damage_at_the_second_project_keeps_the_first_and_stops_the_rest(self):
        for name in ('Second', 'Third'):
            self.plant(self.create_project(self.carl, name))
        order, original = [], http_service.ApiHandler._canonical_owed_for_reconciliation

        def noting(handler, project, *args, **options):
            order.append(project)
            return original(handler, project, *args, **options)
        with mock.patch.object(http_service.ApiHandler, '_canonical_owed_for_reconciliation', noting):
            self.assertNotIn('wake_error', self.owed(self.carl).data)
        self.assertEqual(3, len(order))
        self.assertEqual([(False, False)] * 3, [self.left(project) for project in order])

        def at_the_lookup(block):
            return self.around(http_service.ApiHandler, '_canonical_owed_for_reconciliation', block,
                               lambda _handler, project, *_args: project == order[1])

        def before_the_lookup(block):
            # Seen beside the write of the second project, and gone when the third one is read.
            real = self.backend.waiting_read

            def reading(project, *args, **options):
                if project in order[1:]:
                    self.damage(block if project == order[1] else self.sound['wake_enrollments'])
                return real(project, *args, **options)
            return mock.patch.object(self.backend, 'waiting_read', reading)
        for moment in (at_the_lookup, before_the_lookup):
            for block in self.blocks:
                with self.subTest(moment=moment.__name__, block=block):
                    self.restore(self.prepared)
                    with moment(block):
                        answer = self.owed(self.carl)
                    self.assert_incomplete(answer)
                    self.assertEqual([(False, False), (True, True), (True, True)],
                                     [self.left(project) for project in order])
                    self.assertEqual(self.sound['wake_enrollments'], self.service.state['wake_enrollments'])

    def test_attention_looks_at_its_end_when_it_reconciles_nothing(self):
        """A project that was read incompletely is not reconciled, so no other look of the read sees this damage."""
        original = self.backend.deadline_snapshot
        for name, token in (('own wakes', self.carl), ('no wakes', self.vera)):
            for block in self.blocks:
                with self.subTest(reader=name, block=block):
                    self.restore(self.prepared)

                    def damaging(*args, **options):
                        view = dict(original(*args, **options), complete=False)
                        self.damage(block)
                        return view
                    with mock.patch.object(self.backend, 'deadline_snapshot', damaging):
                        answer = self.request('GET', '/v1/projects/%s/attention' % self.project, token=token)
                    self.assert_incomplete(answer)


class RightsComeFirst(DamagedStore):
    def step_refusals(self):
        """Every refusal a step gives for lack of rights, by caller and step."""
        away = self.request('POST', '/v1/agents', {'name': 'Away', 'working_directory': '/tmp/3czk-away',
                            'projects': [self.other], 'scopes': ['nudges']}, token=self.otto)
        self.assertEqual(201, away.status, away.data)
        payloads = {'claim': {}, 'begin': {'lease': '0' * 32}, 'outcome': {'lease': '0' * 32, 'result': 'accepted'}}
        return {(name, step): self.refusal(self.request('POST', '%s/%s/%s' % (base, self.wake, step), payload,
                                                        token=token))
                for name, base, token in (
                    ('not signed in', self.base, 'x'), ('a person', self.base, self.carl),
                    ('no member', self.base, away.data['credential']['secret']),
                    ('no such project', '/v1/projects/proj_missing0000/wake-requests', self.secret))
                for step, payload in payloads.items()}

    def test_a_step_without_the_right_gets_the_same_refusal(self):
        healthy = self.step_refusals()
        self.assertEqual({401, 403, 404}, {status for status, _, _ in healthy.values()}, healthy)
        self.restore()

        def check(block, readable):
            self.assertEqual(healthy, self.step_refusals())

        self.cells(check)

    def refusals(self):
        """Every refusal a caller without the right gets, by name."""
        hers = {'recipient': self.ids['olive'], 'carrier': self.her_carrier}
        return {name: self.refusal(answer) for name, answer in (
            ('not signed in', self.request('PUT', self.base + '/enrollment', {}, token='x')),
            ('a carrier credential', self.put(token=self.secret)),
            ('no member', self.put(token=self.otto)),
            ("another person's recipient", self.put(**hers)),
            ("another person's recipient, off", self.put('off', **hers)),
            ("another person's carrier", self.put(carrier=self.her_carrier)),
            ('no such project', self.request('PUT', '/v1/projects/proj_missing0000/wake-requests/enrollment', {
                'recipient': self.actor, 'carrier': self.carrier_id, 'kind': 'off'}, token=self.carl)))}

    def test_a_caller_without_the_right_gets_the_same_refusal(self):
        healthy = self.refusals()
        self.assertEqual({401, 403, 404}, {status for status, _, _ in healthy.values()}, healthy)
        def check(block, readable):
            self.assertEqual(healthy, self.refusals())

        self.cells(check)

    def test_an_enrollment_held_by_another_owner_stays_not_found(self):
        held = dict(self.sound['wake_enrollments'][self.own_key], owner=self.ids['olive'])
        for name, entry in (('sound', held), ('damaged, its owner readable', dict(held, kind=None))):
            for others in ({}, {'damaged': {}}):
                with self.subTest(entry=name, others=others):
                    self.restore()
                    block = dict(others, **{self.own_key: entry})
                    self.damage(block)
                    self.assertEqual(404, self.put('off').status)
                    self.assertEqual(block, self.saved(('wake_enrollments',))['wake_enrollments'])


    def test_an_owner_that_is_no_name_is_damage_and_not_another_owner(self):
        for owner in (123, '', None, ['x'], True):
            with self.subTest(owner=owner):
                self.restore()
                block = {self.own_key: dict(self.sound['wake_enrollments'][self.own_key], owner=owner)}
                self.damage(block)
                status, code, message = self.refusal(self.put('off'))
                self.assertEqual((503, 'unavailable'), (status, code))
                self.assertTrue(message.startswith(ERROR), message)
                self.assertEqual(block, self.saved(('wake_enrollments',))['wake_enrollments'])


class ReconcileKeepsTheDamage(DamagedStore):
    """H1: this process could not save an ``off``, and meanwhile another writer left a damaged block in the file."""
    WAKE = ('wake_enrollments',) + ALL

    def stored(self):
        with open(self.service.store.path, encoding='utf-8') as handle:
            return json.load(handle)

    def reconcile(self, damaged):
        """carl's ``off`` and olive's logout stay unsaved behind the busy lock; ``damaged`` is put into the file."""
        real = http_auth.file_lock

        def held(path, *args, **options):
            if not options.get('shared'):
                raise TimeoutError('held by the test')
            return real(path, *args, **options)
        self.restore()
        theirs = self.stored()
        theirs['wake_enrollments'] = copy.deepcopy(damaged)
        digests = {digest for digest, session in theirs['sessions'].items()
                   if session['user_id'] == self.ids['olive'] and not session.get('revoked')}
        self.assertTrue(digests)
        with mock.patch.object(http_auth, 'file_lock', held):
            answer = self.put('off')
            self.assertEqual((503, 'uncertain'), self.refusal(answer)[:2], answer.data)
            for digest in digests:
                with self.assertRaises(http_auth.StateLockBusy):
                    self.service.revoke_session(digest)
        self.assertIsNotNone(self.service.store.unsaved_since)
        self.assertNotIn(self.own_key, self.service.state['wake_enrollments'])
        temporary = Path(str(self.service.store.path) + '.other')
        temporary.write_text(json.dumps(theirs), encoding='utf-8')
        os.replace(temporary, self.service.store.path)
        with contextlib.redirect_stderr(io.StringIO()):
            self.service.store.refresh_authority(reload=True)
        self.assertIsNone(self.service.store.unsaved_since)
        after = self.stored()
        for digest in digests:
            for state in (after, self.service.state):
                self.assertIs(True, state['sessions'].get(digest, {'revoked': True}).get('revoked'))
        [event] = [event for event in after['audit'] if event['action'] == 'state.reconcile']
        return theirs, after, event['reason']

    def test_a_damaged_block_in_the_newer_file_takes_nothing_of_the_wake_fields(self):
        sound = self.sound['wake_enrollments']
        for name, damaged in (
                ('own entry', dict(sound, **{self.own_key: {}})), ('her entry', dict(sound, **{self.her_key: {}})),
                ('a wrong key', dict(sound, wrong=sound[self.own_key])), ('no object', [1]), ('null', None)):
            with self.subTest(damage=name):
                theirs, after, reason = self.reconcile(damaged)
                for field in self.WAKE:
                    self.assertEqual(theirs.get(field, 'absent'), after.get(field, 'absent'), field)
                    self.assertEqual(theirs.get(field, 'absent'), self.service.state.get(field, 'absent'), field)
                self.assertEqual('pending', after['wake_requests'][self.wake]['state'])
                dropped = reason.split(';')[0]
                for field in ('wake_enrollments', 'wake_requests', 'wake_ended_enrollments'):
                    self.assertRegex(dropped, r'[ :]%s(,|$)' % field)

    def test_a_sound_block_is_reconciled_as_ever(self):
        theirs, after, _reason = self.reconcile(self.sound['wake_enrollments'])
        self.assertEqual([self.her_key], list(after['wake_enrollments']))
        self.assertEqual(after['wake_enrollments'], self.service.state['wake_enrollments'])

    def test_the_function_leaves_every_wake_field_and_carries_the_rest(self):
        def state(entry, credential, **wakes):
            fields = {field: {'x': {'state': 'old'}, 'y': {}} for field in ALL}
            fields.update(wakes, wake_enrollments=entry, credentials=credential, audit=[])
            return fields
        sound = self.sound['wake_enrollments']
        less = {field: {'y': {}} for field in ALL}
        mine = state({self.her_key: sound[self.her_key]}, {}, **less)
        for block in ({self.own_key: {}, self.her_key: sound[self.her_key]}, 'x', None):
            with self.subTest(block=block):
                theirs = state(block, {'c': {'id': 'c'}})
                before = copy.deepcopy(theirs)
                carried, dropped = http_auth.reconcile_states(state(sound, {'c': {'id': 'c'}}), mine, theirs)
                self.assertEqual(dict(before, credentials={}), theirs)
                self.assertEqual(['credentials/c'], carried)
                self.assertEqual(sorted(self.WAKE), sorted(dropped))
        theirs = state(sound, {'c': {'id': 'c'}})
        _carried, dropped = http_auth.reconcile_states(state(sound, {'c': {'id': 'c'}}), mine, theirs)
        self.assertEqual(({}, [self.her_key], []), (theirs['credentials'], list(theirs['wake_enrollments']), dropped))
        self.assertTrue(all(list(theirs[field]) == ['y'] for field in ALL))


class ReconcileNamesWhatItDropped(unittest.TestCase):
    """The ``state.reconcile`` event has 200 characters. The wake fields come first in them, and each one whole."""
    FIELDS = ('wake_enrollments', 'wake_ended_enrollments', 'wake_requests', 'wake_heartbeats',
              'wake_retired_requests', 'wake_owed_crossings', 'wake_undelivered')
    OTHERS = ['%s_setting_with_a_rather_long_name_%02d' % (letter, number) for letter in 'az' for number in range(25)]

    def reconcile(self, changes):
        """Unsaved ``changes`` meet a newer file with a damaged block. The audit reason, the stderr line, the counts."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            store = http_auth.Store(path)
            store.save()
            other = http_auth.Store(path)
            other.state['wake_enrollments'] = [1]
            other.save()
            store.state.update(copy.deepcopy(changes))
            said, counts, real = io.StringIO(), [], http_auth.reconcile_states

            def counted(*args, **options):
                carried, dropped = real(*args, **options)
                counts.extend((len(dropped), len(carried)))
                return carried, dropped
            with mock.patch.object(http_auth, 'reconcile_states', counted), contextlib.redirect_stderr(said):
                store._reconcile(5)
            stored = json.loads(path.read_text(encoding='utf-8'))
        [event] = [event for event in stored['audit'] if event['action'] == 'state.reconcile']
        [line] = said.getvalue().splitlines()
        return event['reason'], line, counts

    def names(self, text, counts):
        """The names in ``text``, which has the one form, with both counts whole."""
        head, tail = 'dropped %d: ' % counts[0], '; carried %d' % counts[1]
        self.assertIn(head, text)
        self.assertTrue(text.rstrip("'").endswith(tail), text)
        return text[text.index(head) + len(head):text.rindex(tail)].split(', ')

    def test_the_seven_wake_fields_beside_many_others(self):
        self.assertEqual(sorted(self.FIELDS), sorted(ALL + ('wake_enrollments',)))
        wakes = {field: {'x': {}} for field in self.FIELDS}
        for others in (self.OTHERS, self.OTHERS[:1], self.OTHERS[:3]):
            with self.subTest(others=len(others)):
                reason, line, counts = self.reconcile(dict(wakes, **dict.fromkeys(others, 1)))
                self.assertEqual(7 + len(others), counts[0])
                self.assertLessEqual(len(reason), 200)
                told = self.names(reason, counts)
                self.assertEqual([*self.FIELDS, *sorted(others)][:len(told) - 1], told[:-1])
                self.assertGreater(len(told), 7)
                self.assertEqual('...' if len(others) > 1 else others[0], told[-1])
                told = self.names(line, counts)
                self.assertEqual([*self.FIELDS, *sorted(others)][:40], told[:40])
                self.assertEqual(['...'] if len(others) > 33 else [], told[40:])

    def test_the_seven_alone_are_all_of_the_list(self):
        reason, line, counts = self.reconcile({field: {'x': {}} for field in self.FIELDS})
        self.assertEqual(list(self.FIELDS), self.names(reason, counts))
        self.assertEqual(list(self.FIELDS), self.names(line, counts))

    def test_some_wake_fields_leave_room_for_others(self):
        changes = {'wake_undelivered': {'x': {}}, 'wake_requests': {'x': {}}, **dict.fromkeys(self.OTHERS, 1)}
        reason, _line, counts = self.reconcile(changes)
        self.assertLessEqual(len(reason), 200)
        told = self.names(reason, counts)
        self.assertEqual(['wake_requests', 'wake_undelivered', *self.OTHERS[:len(told) - 3], '...'], told)
        self.assertGreater(len(told), 4)

    def test_no_wake_field(self):
        reason, line, counts = self.reconcile(dict.fromkeys(self.OTHERS, 1))
        self.assertLessEqual(len(reason), 200)
        told = self.names(reason, counts)
        self.assertEqual([*self.OTHERS[:len(told) - 1], '...'], told)
        self.assertGreater(len(told), 3)
        self.assertEqual([*self.OTHERS[:40], '...'], self.names(line, counts))
        reason, _line, counts = self.reconcile(dict.fromkeys(self.OTHERS[:2], 1))
        self.assertEqual(self.OTHERS[:2], self.names(reason, counts))

    def test_one_name_that_does_not_fit(self):
        for changes, first in (({'x' * 300: 1}, []), ({'x' * 300: 1, 'wake_requests': {'x': {}}}, ['wake_requests'])):
            with self.subTest(first=first):
                reason, _line, counts = self.reconcile(changes)
                self.assertLessEqual(len(reason), 200)
                self.assertEqual([*first, '...'], self.names(reason, counts))


class SoundStoreIsUnchanged(DamagedStore):
    def test_the_route_writes_every_kind_as_a_sound_entry(self):
        for kind in ('desktop', 'parked', 'inbox'):
            with self.subTest(kind=kind):
                self.restore()
                self.assertEqual(200, self.put(kind).status)
                block = self.saved(('wake_enrollments',))['wake_enrollments']
                self.assertEqual({self.own_key, self.her_key}, set(block))
                self.assertEqual(kind, block[self.own_key]['kind'])
                self.assertIs(False, wake_delivery.enrollments_damaged(block))
                self.assertEqual(block, wake_delivery.sound_enrollments(block))
                self.assertIs(True, self.read().data['complete'])

    def test_the_route_and_the_rule_take_the_same_unix_uids(self):
        for uid, sound in ((1, True), (2147483647, True), (0, False), (-1, False), (2147483648, False), (True, False),
                           (1.0, False), ('1', False), (None, False)):
            with self.subTest(uid=uid):
                self.restore()
                self.assertEqual(200 if sound else 422, self.put('inbox', unix_uid=uid).status)
                entry = dict(self.sound['wake_enrollments'][self.own_key], kind='inbox', unix_uid=uid)
                self.assertIs(not sound, wake_delivery.enrollments_damaged({self.own_key: entry}))

    def test_an_extra_member_is_no_damage(self):
        entry = dict(self.sound['wake_enrollments'][self.own_key], note='x')
        self.assertIs(False, wake_delivery.enrollments_damaged({self.own_key: entry}))

    def test_absent_and_empty_blocks_are_sound(self):
        for name, block in (('absent', ABSENT), ('{}', {})):
            with self.subTest(block=name):
                self.restore()
                self.damage(block)
                feed = self.read()
                self.assertEqual((200, [], True), (feed.status, feed.data['items'], feed.data['complete']))
                self.assertNotIn('wake_error', feed.data)
                self.assertEqual('absent' if block is ABSENT else {},
                                 self.saved(('wake_enrollments',))['wake_enrollments'])
                self.assertNotIn('wake_error', self.owed(self.carl).data)
                self.assertEqual(404, self.step(self.wake, 'claim').status)
                self.assertEqual(200, self.put().status)
                self.assertEqual({self.own_key: self.sound['wake_enrollments'][self.own_key]},
                                 self.saved(('wake_enrollments',))['wake_enrollments'])

    def test_an_enrollment_that_is_not_live_still_goes_with_its_requests(self):
        self.service.state['agents'][self.her_carrier]['enabled'] = False
        self.assertNotIn('wake_error', self.feed())
        self.assertEqual([self.own_key], list(self.saved(('wake_enrollments',))['wake_enrollments']))
        self.assertEqual('withdrawn', self.service.state['wake_requests'][self.her_wake]['state'])

    def test_off_still_ends_the_enrollment(self):
        self.assertEqual(200, self.put('off').status)
        self.assertEqual([self.her_key], list(self.saved(('wake_enrollments',))['wake_enrollments']))
        self.assertEqual('withdrawn', self.service.state['wake_requests'][self.wake]['state'])


class OneRule(DamagedStore):
    """Every reader of the block judges it with ``wake_delivery.sound_enrollment``, an entry with its key."""

    def test_a_key_counts_with_its_entry(self):
        own = self.sound['wake_enrollments'][self.own_key]
        for key in ('x', '', 1, None, (1, 2), self.own_key.upper(), self.her_key):
            for block in ({key: own}, {self.own_key: own, key: own}):
                with self.subTest(key=key, entries=len(block)):
                    self.assertIs(True, wake_delivery.enrollments_damaged(block))
                    self.assertEqual({self.own_key: own} if len(block) == 2 else {},
                                     wake_delivery.sound_enrollments(block))

    def test_the_own_bindings_need_the_right_key(self):
        own = self.sound['wake_enrollments'][self.own_key]
        self.assertEqual([self.wake], [item['id'] for item in self.read().data['items']])
        lease = self.leased()
        self.step(self.wake, 'begin', lease=lease)
        self.step(self.wake, 'outcome', lease=lease, result='accepted')
        path = '/v1/projects/%s/attention' % self.project
        self.assertTrue(self.request('GET', path, token=self.carl).data.get('wake_receipts'))
        self.damage({'wrong': own})
        answer = self.request('GET', path, token=self.carl)
        self.assert_incomplete(answer)
        self.assertFalse(answer.data.get('wake_receipts'), answer.data)

    def attempt(self, call):
        try:
            return call()
        except Exception as error:
            self.fail('raised %r' % error)

    def test_live_enrollments_hold_only_sound_entries(self):
        def check(block, readable):
            live = self.attempt(self.service.live_wake_enrollments)
            sound = {key: entry for key, entry in (block.items() if isinstance(block, dict) else ())
                     if (key, entry) in ((self.own_key, self.sound['wake_enrollments'][self.own_key]),
                                         (self.her_key, self.sound['wake_enrollments'][self.her_key]))}
            self.assertEqual(sound, live)

        self.cells(check)

    def test_readers_follow_the_rule_when_it_changes(self):
        with mock.patch.object(wake_delivery, 'sound_enrollment', return_value=False):
            self.assert_incomplete(self.read())
            self.assertEqual(503, self.put().status)
            self.assertEqual(ERROR, self.owed(self.carl).data.get('wake_error'))
            self.assertEqual({}, self.service.live_wake_enrollments())
        self.assertEqual(self.sound['wake_enrollments'], self.saved(('wake_enrollments',))['wake_enrollments'])


class EndpointReader(native.EndpointBackendMeOwedTests):
    """The endpoint's own read of the stored enrollment, for the wake-owed view a deployed service asks for."""
    for _name in unittest.defaultTestLoader.getTestCaseNames(native.EndpointBackendMeOwedTests):
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc)
        self.ep_rows['alpha'] = [native.make_open_task('alpha-3czk', self.ids['carl'], now - timedelta(hours=2))]
        made = self.request('POST', '/v1/agents', {'name': 'Native3czk', 'working_directory': '/tmp/native-3czk',
                            'projects': ['alpha'], 'scopes': ['nudges']}, token=self.carl)
        self.assertEqual(201, made.status, made.data)
        self.carrier_id, self.secret = made.data['agent']['id'], made.data['credential']['secret']
        self.base = '/v1/projects/alpha/wake-requests'
        answer = self.request('PUT', self.base + '/enrollment', {
            'recipient': self.ids['carl'], 'carrier': self.carrier_id, 'kind': 'parked'}, token=self.carl)
        self.assertEqual(200, answer.status, answer.data)
        self.sound = copy.deepcopy(self.service.state['wake_enrollments'])
        [self.key] = self.sound

    def view(self, block):
        self.service.state['wake_enrollments'] = copy.deepcopy(block)
        self.service.store.save()
        config = http_authority.AuthorityConfig(str(self.store.path), str(self.store.path) + '.lock')
        return endpoint.execute(self.ep_root, {
            'project': 'alpha', 'actor': config.service_namespace + '/read', 'action': 'work',
            'args': ['--limit', '100', '--json'], 'wake_owed_recipient': self.ids['carl'],
            'carrier': self.carrier_id, 'owner': self.ids['carl'],
            'attention_now': datetime.fromtimestamp(self.clock[0], tz=timezone.utc).isoformat()},
            authority_config=config)

    def test_a_damaged_block_is_named_and_a_sound_entry_beside_damage_is_served(self):
        no_uid = dict(self.sound[self.key], kind='inbox')
        own = self.sound[self.key]
        for block in ([1], 'x', 5, [], '', 0, None, {self.key: {}}, {self.key: 5}, {self.key: no_uid}, {'wrong': own},
                      {self.key: dict(own, kind='parkd')}, {self.key: dict(no_uid, unix_uid=0)},
                      {self.key: dict(own, carrier='')}):
            with self.subTest(block=block):
                try:
                    self.view(block)
                except ValueError as error:
                    self.assertEqual(ERROR, str(error))
                except Exception as error:
                    self.fail('raised %r' % error)
                else:
                    self.fail('a damaged enrollment was served')
        for block in (self.sound, dict(self.sound, damaged={})):
            with self.subTest(block=block):
                self.service.state['wake_enrollments'] = copy.deepcopy(block)
                self.service.store.save()
                now = datetime.fromtimestamp(self.clock[0], tz=timezone.utc)
                try:
                    view = self.backend.owed_for_wake('alpha', now, self.ids['carl'], self.sound[self.key])
                except Exception as error:
                    self.fail('raised %r' % error)
                self.assertEqual(['alpha-3czk'], [item['task'] for item in view['items']])
        with self.assertRaisesRegex(ValueError, 'no longer current'):
            self.view({})

    def test_the_feed_through_the_endpoint(self):
        self.service.state['wake_enrollments'] = dict(self.sound, damaged={})
        self.service.store.save()
        answer = self.request('GET', self.base, token=self.secret)
        self.assertEqual((200, False, ERROR), (answer.status, answer.data.get('complete'),
                                               answer.data.get('wake_error')), answer.data)
        self.assertEqual(['alpha-3czk'], [item['task'] for item in answer.data['items']])
        self.assertEqual(dict(self.sound, damaged={}), self.service.state['wake_enrollments'])


def wake_id(number):
    return 'wake-%064x' % number


class CarrierGoesOn(unittest.TestCase):
    """M2: one outcome that the service cannot take stops nothing else, and the operator reads it once."""
    DAMAGED = HttpApiError(503, 'unavailable', ERROR, None, 'req_1')

    def carrier(self, offers=(), refused=None, feeds=()):
        """A carrier over a service in memory. ``refused``: {id: the error its outcome gets}. ``feeds``: what each
        feed holds beyond its items, or an error to raise."""
        self.calls, self.delivered, feeds, done = [], [], list(feeds), set()
        self.refused, self.offers = dict(refused or {}), list(offers)

        def request(method, path, body=None):
            if method == 'GET':
                self.calls.append('feed')
                more = feeds.pop(0) if feeds else {}
                if isinstance(more, Exception):
                    raise more
                return dict({'items': [{'id': key, 'kind': 'parked', 'recipient': 'a'} for key in self.offers],
                             'cursor': 'c', 'poll_after': 15}, **more)
            key, step = path.split('/')[-2:]
            self.calls.append((step, key))
            if step == 'claim':
                if key in done:
                    raise HttpApiError(409, 'conflict', 'Wake request lease is unavailable')
                return {'lease': 'l' * 32}
            if step == 'begin':
                return {'deliver': True}
            if key in self.refused:
                raise self.refused[key]
            done.add(key)
            return {'recorded': True}
        adapter = mock.Mock(deliver=lambda recipient, key: self.delivered.append(key) or 'accepted')
        return wake_delivery.Carrier(request, 'p', {'parked': adapter})

    def test_the_rest_goes_on_beside_an_outcome_that_is_refused_with_503(self):
        first, second, third, offer = (wake_id(number) for number in range(4))
        carrier = self.carrier([offer], {first: self.DAMAGED, third: self.DAMAGED})
        receipts = {key: {'lease': 'x', 'result': 'accepted'} for key in (first, second, third)}
        carrier.unreported.update(receipts)
        try:
            self.assertEqual(15, carrier.pass_once())
        except HttpApiError as error:
            self.fail('raised %r' % error)
        self.assertEqual([offer], self.delivered)
        self.assertEqual({first: receipts[first], third: receipts[third]}, carrier.unreported)
        self.assertEqual([('outcome', key) for key in (first, second, third)], self.calls[1:4])
        self.refused.clear()
        self.offers.clear()
        carrier.pass_once()
        self.assertEqual({}, carrier.unreported)

    def test_an_offer_whose_outcome_is_still_unreported_is_not_delivered_again(self):
        owed, other = wake_id(1), wake_id(2)
        carrier = self.carrier([owed, other], {owed: self.DAMAGED})
        carrier.unreported[owed] = {'lease': 'x', 'result': 'accepted'}
        try:
            carrier.pass_once()
        except HttpApiError as error:
            self.fail('raised %r' % error)
        self.assertEqual([other], self.delivered)
        self.assertNotIn(('claim', owed), self.calls)
        self.assertEqual([owed], list(carrier.unreported))

    def test_every_other_status_is_as_before(self):
        owed, offer = wake_id(1), wake_id(2)
        for status in (400, 401, 403, 429, 500, 502, 504):
            with self.subTest(status=status):
                carrier = self.carrier([offer], {owed: HttpApiError(status, 'x', 'x')})
                carrier.unreported[owed] = {}
                with self.assertRaises(HttpApiError):
                    carrier.pass_once()
                self.assertEqual(([], [owed]), (self.delivered, list(carrier.unreported)))
        for status in (404, 409):
            with self.subTest(status=status):
                carrier = self.carrier([offer], {owed: HttpApiError(status, 'x', 'x')})
                carrier.unreported[owed] = {}
                carrier.pass_once()
                self.assertEqual(([offer], []), (self.delivered, list(carrier.unreported)))

    def lines(self, carrier, passes, before=None):
        """What the foreground carrier writes on stderr in that many passes, by pass."""
        class Enough(Exception):
            pass
        said, err = [], io.StringIO()

        def sleep(_delay):
            said.append(err.getvalue().splitlines()[sum(map(len, said)):])
            if len(said) == passes:
                raise Enough()
            if before:
                before(len(said))
        with contextlib.redirect_stderr(err), self.assertRaises(Enough):
            wake_carrier.foreground(carrier, sleep=sleep)
        return said

    def test_a_feed_with_an_error_is_said_once_and_so_is_its_end(self):
        wrong = {'wake_error': ERROR, 'complete': False}
        carrier = self.carrier(feeds=[{}, wrong, wrong, OSError('down'), HttpApiError(503, 'x', 'x'), wrong, {}, {},
                                      wrong])
        said = self.lines(carrier, 9)
        self.assertEqual([0, 1, 0, 0, 0, 0, 1, 0, 1], [len(some) for some in said], said)
        self.assertIn(ERROR, said[1][0])
        self.assertNotIn(ERROR, said[6][0])
        self.assertEqual(said[1], said[8])

    def test_a_refused_outcome_is_said_once_and_so_is_its_end(self):
        first, second = wake_id(1), wake_id(2)
        carrier = self.carrier([first], {first: self.DAMAGED, second: self.DAMAGED})

        def before(number):
            if number == 1:
                self.offers.append(second)
            elif number == 3:
                del self.refused[first]
            elif number == 4:
                self.refused.clear()
                self.offers.clear()
        said = self.lines(carrier, 7, before)
        self.assertEqual([1, 0, 0, 0, 1, 0, 0], [len(some) for some in said], said)
        self.assertIn(ERROR, said[0][0])
        self.assertEqual([first, second], self.delivered)

    def one_pass(self, carrier):
        """A pass, which the service may end with a 503."""
        try:
            carrier.pass_once()
        except HttpApiError as error:
            self.assertEqual(503, error.status)

    def test_a_service_that_refuses_for_long_is_owed_a_bounded_number(self):
        self.assertEqual(100, getattr(wake_delivery, 'MAX_UNREPORTED', None))
        wakes = [wake_id(number) for number in range(150)]
        carrier = self.carrier([], dict.fromkeys(wakes, self.DAMAGED))
        deliver, most = carrier.adapters['parked'].deliver, []
        carrier.adapters['parked'].deliver = lambda *args: most.append(len(carrier.unreported)) or deliver(*args)
        for number in range(len(wakes)):
            self.offers[:] = [key for key in wakes[:number + 1] if key not in self.delivered]
            self.calls.clear()
            owed = list(carrier.unreported)
            self.one_pass(carrier)
            most.append(len(carrier.unreported))
            self.assertEqual([('outcome', key) for key in owed], self.calls[1:1 + len(owed)], 'the retries go on')
        self.assertEqual(100, max(most))
        self.assertEqual(wakes[:100], self.delivered)
        self.assertEqual([], [call for call in self.calls if call[0] == 'claim'], 'nothing new is claimed')
        self.refused.clear()
        self.offers[:] = wakes[100:]
        self.one_pass(carrier)
        self.assertEqual({}, carrier.unreported)
        self.assertEqual(dict.fromkeys(wakes, 1), dict(collections.Counter(self.delivered)))

    def full(self, owed, offers):
        """A carrier that owes ``owed`` outcomes, all refused, with that many new offers, refused too."""
        old, new = [wake_id(1000 + number) for number in range(owed)], [wake_id(number) for number in range(offers)]
        carrier = self.carrier(new, dict.fromkeys(old + new, self.DAMAGED))
        carrier.unreported.update((key, {'lease': 'x', 'result': 'accepted'}) for key in old)
        return carrier, old, new

    def test_the_bound_holds_inside_a_pass(self):
        carrier, _old, new = self.full(99, 3)
        for _ in range(3):
            self.one_pass(carrier)
            self.assertEqual((new[:1], 100), (self.delivered, len(carrier.unreported)))

    def test_it_claims_again_in_the_pass_in_which_a_receipt_goes(self):
        for name, error in (('accepted', None), ('404', HttpApiError(404, 'not_found', 'x')),
                            ('409', HttpApiError(409, 'conflict', 'x'))):
            with self.subTest(name):
                carrier, old, new = self.full(100, 2)
                self.one_pass(carrier)
                self.assertEqual([], self.delivered)
                if error is None:
                    del self.refused[old[7]]
                else:
                    self.refused[old[7]] = error
                self.one_pass(carrier)
                self.assertEqual(new[:1], self.delivered)
                self.assertNotIn(old[7], carrier.unreported)
                self.assertEqual(100, len(carrier.unreported))

    STOPS = 'Wake carrier: no new wake is claimed: 100 outcomes are owed'
    AGAIN = 'Wake carrier: new wakes are claimed again'

    def test_that_nothing_new_is_claimed_is_said_once_and_so_is_its_end(self):
        """Room alone is no end: it is said when a wake is claimed again."""
        carrier, old, _new = self.full(99, 3)

        def before(number):
            if number == 3:
                self.offers.clear()
                del self.refused[old[0]]
            elif number == 4:
                self.offers.append(wake_id(500))
            elif number == 5:
                self.refused.clear()
        said = self.lines(carrier, 7, before)
        self.assertEqual([2, 0, 0, 0, 1, 1, 0], [len(some) for some in said], said)
        self.assertIn(ERROR, said[0][0])
        self.assertEqual([self.STOPS], said[0][1:])
        self.assertEqual([self.AGAIN], said[4])
        self.assertNotIn('claim', said[5][0])

    def test_claiming_again_and_stopping_again_in_one_pass_are_both_said(self):
        carrier, old, new = self.full(100, 3)

        def before(number):
            if number in (2, 4):
                del self.refused[old[number]]
        said = self.lines(carrier, 6, before)
        self.assertEqual([self.STOPS], said[0][1:])
        self.assertEqual([[], [self.AGAIN, self.STOPS]] * 2 + [[]], said[1:])
        self.assertEqual((new[:2], 100), (self.delivered, len(carrier.unreported)))

    def test_a_pass_that_claims_many_says_it_once(self):
        carrier, old, new = self.full(100, 3)

        def before(number):
            if number == 1:
                for key in old[:5] + new[:2]:
                    del self.refused[key]
        said = self.lines(carrier, 3, before)
        self.assertEqual([[self.AGAIN], []], said[1:])
        self.assertEqual((new, 96), (self.delivered, len(carrier.unreported)))

    def test_room_without_a_wake_that_is_claimed_says_nothing(self):
        for name in ('no offer', 'an offer that is gone'):
            with self.subTest(name):
                carrier, old, new = self.full(100, 1)
                if name == 'no offer':
                    self.offers.clear()
                request = carrier.request

                def gone(method, path, body=None):
                    if path.endswith('/claim'):
                        raise HttpApiError(404, 'not_found', 'Wake request not found')
                    return request(method, path, body)
                carrier.request = gone
                said = self.lines(carrier, 4, lambda number: number == 1 and self.refused.pop(old[0]))
                self.assertEqual([self.STOPS], said[0][1:])
                self.assertEqual([[]] * 3, said[1:])
                self.assertEqual(([], 99), (self.delivered, len(carrier.unreported)))

    def test_an_error_that_ends_the_pass_does_not_lose_the_lines(self):
        """Also one that ends the carrier, and one that comes between the claim and the delivery."""
        for name, step, error, ends, stops in (
                ('the network', 'outcome', OSError('down'), False, True),
                ('no right any more', 'outcome', HttpApiError(401, 'unauthenticated', 'x'), True, True),
                ('another refusal', 'begin', HttpApiError(500, 'x', 'x'), False, False),
                ('no right to begin', 'begin', HttpApiError(403, 'forbidden', 'x'), True, False),
                ('a fault', 'begin', ValueError('x'), True, False)):
            with self.subTest(name):
                carrier, old, new = self.full(100, 1)
                request = carrier.request

                def failing(method, path, body=None):
                    if path.endswith('%s/%s' % (new[0], step)):
                        raise error
                    return request(method, path, body)
                carrier.request = failing

                class Enough(Exception):
                    pass
                err, said, ended = io.StringIO(), [], None

                def sleep(_delay):
                    said.append(err.getvalue().splitlines())
                    if len(said) == 2:
                        raise Enough()
                    self.refused.pop(old[0], None)
                with contextlib.redirect_stderr(err):
                    try:
                        wake_carrier.foreground(carrier, sleep=sleep)
                    except Exception as raised:
                        ended = raised
                self.assertIs(type(error) if ends else Enough, type(ended), repr(ended))
                self.assertEqual(1 if ends else 2, len(said))
                self.assertEqual([self.AGAIN] + [self.STOPS] * stops, err.getvalue().splitlines()[len(said[0]):])

    def test_a_refusal_without_a_text_is_still_told(self):
        for text in ('', ' \n', None):
            for owed in (True, False):
                with self.subTest(text=text, owed=owed):
                    key = wake_id(1)
                    carrier = self.carrier([] if owed else [key], {key: HttpApiError(503, 'unavailable', text)})
                    if owed:
                        carrier.unreported[key] = {}
                    said = self.lines(carrier, 4, lambda number: number == 2 and self.refused.clear())
                    self.assertEqual([1, 0, 1, 0], [len(some) for some in said], said)
                    self.assertRegex(said[0][0], r'tried again: \w')
                    self.assertNotIn('None', said[0][0])

    def test_the_two_are_told_apart(self):
        owed = wake_id(1)
        carrier = self.carrier([], {owed: self.DAMAGED}, [{'wake_error': 'feed text'}, {'wake_error': 'feed text'}, {}])
        carrier.unreported[owed] = {}
        said = self.lines(carrier, 3)
        self.assertEqual([2, 0, 1], [len(some) for some in said], said)
        self.assertEqual(1, sum('feed text' in line for line in said[0]))
        self.assertEqual(1, sum(ERROR in line for line in said[0]))

    def test_the_text_is_one_clean_bounded_line_without_the_credential(self):
        secret = 'synthetic-3czk-credential'
        text = 'a\nb\x1b[31m\u202e ' + secret + ' ' + 'x' * 5000
        owed = wake_id(1)
        carrier = self.carrier([], {owed: HttpApiError(503, 'unavailable', text)}, [{'wake_error': text}])
        carrier.unreported[owed] = {}

        @contextlib.contextmanager
        def config(_path):
            yield io.StringIO(json.dumps({'server': 'unused', 'token': secret, 'project': 'p'}))
        err = io.StringIO()
        with mock.patch.object(wake_carrier, 'open_config', config), \
             mock.patch.object(wake_carrier, 'carrier_lock', lambda path: contextlib.nullcontext()), \
             mock.patch.object(wake_carrier, 'Client'), \
             mock.patch.object(wake_carrier, 'Carrier', return_value=carrier), \
             mock.patch.dict(wake_carrier.foreground.__kwdefaults__, sleep=mock.Mock(side_effect=KeyboardInterrupt)), \
             contextlib.redirect_stderr(err), self.assertRaises(KeyboardInterrupt):
            wake_carrier.main(['--config', 'unused'])
        written = err.getvalue()
        self.assertEqual(2, len(written.splitlines()), written)
        self.assertNotIn(secret, written)
        self.assertTrue(all(ch == '\n' or ' ' <= ch <= '~' for ch in written), ascii(written))
        self.assertLess(max(map(len, written.splitlines())), 400)

    def test_a_closed_stderr_does_not_stop_the_carrier(self):
        carrier = self.carrier(feeds=[{'wake_error': ERROR}] * 3)
        passes = []

        def sleep(_delay):
            passes.append(1)
            if len(passes) == 3:
                raise KeyboardInterrupt
        broken = mock.Mock(write=mock.Mock(side_effect=BrokenPipeError()), flush=mock.Mock())
        with mock.patch.object(sys, 'stderr', broken):
            with self.assertRaises(KeyboardInterrupt):
                wake_carrier.foreground(carrier, sleep=sleep)
        self.assertEqual(3, len(passes))
        self.assertTrue(broken.write.called)


class CarrierBesideTheDamage(DamagedStore):
    def test_the_own_wake_is_delivered_beside_an_outcome_that_cannot_be_judged(self):
        def request(method, path, body=None):
            answer = self.request(method, path, body, token=self.secret)
            if answer.status >= 400:
                status, code, message = self.refusal(answer)
                raise HttpApiError(status, code, message)
            return answer.data
        self.damage(dict(self.sound['wake_enrollments'], **{self.her_key: {}}))
        delivered = []
        adapter = mock.Mock(deliver=lambda recipient, key: delivered.append(key) or 'accepted')
        carrier = wake_delivery.Carrier(request, self.project, {'parked': adapter})
        gone = wake_id(0)
        carrier.unreported[gone] = {'lease': '0' * 32, 'result': 'accepted'}
        try:
            carrier.pass_once()
        except HttpApiError as error:
            self.fail('raised %r' % error)
        self.assertEqual([self.wake], delivered)
        self.assertEqual([gone], list(carrier.unreported))
        self.damage(self.sound['wake_enrollments'])
        carrier.pass_once()
        self.assertEqual({}, carrier.unreported)


class OnlyAMissingFcntlSkips(unittest.TestCase):
    """L3: tests/test_owed_r2_664.py loads without the endpoint only where ``fcntl`` is missing."""

    def load(self, name):
        kit = Path(__file__).resolve().parents[1]
        code = ('import builtins, sys\n'
                'sys.path[:0] = [%r, %r]\n'
                'import client, http_auth, http_service, work\n'
                'sys.modules.pop("endpoint", None)\n'
                'real = builtins.__import__\n'
                'def broken(name, *args, **more):\n'
                '    if name == "endpoint":\n'
                '        raise ModuleNotFoundError("No module named " + %r, name=%r)\n'
                '    return real(name, *args, **more)\n'
                'builtins.__import__ = broken\n'
                'import test_owed_r2_664 as module\n'
                'print(module.endpoint)\n' % (str(kit), str(kit / 'tests'), name, name))
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=120)

    def test_another_missing_module_is_not_hidden(self):
        ran = self.load('fcntl')
        self.assertEqual((0, 'None'), (ran.returncode, ran.stdout.strip()), ran.stderr[-400:])
        ran = self.load('waits_that_is_missing')
        self.assertNotEqual(0, ran.returncode, ran.stdout)
        self.assertIn('waits_that_is_missing', ran.stderr)
        ran = self.load('endpoint')
        self.assertNotEqual(0, ran.returncode, ran.stdout)
        self.assertIn("No module named endpoint", ran.stderr)

    def test_an_endpoint_that_a_test_blocks_is_no_missing_one(self):
        kit = Path(__file__).resolve().parents[1]
        code = ('import sys\n'
                'sys.path[:0] = [%r, %r]\n'
                'sys.modules["endpoint"] = None\n'
                'import test_owed_r2_664 as module\n'
                'print(module.endpoint)\n' % (str(kit), str(kit / 'tests')))
        ran = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=120)
        self.assertEqual((0, 'None'), (ran.returncode, ran.stdout.strip()), ran.stderr[-400:])


class AMarkIsClearedOnlyByItsOwnDelivery(followups.FollowUpCase):
    """Item 8: the loop that clears an earlier kit's mark. The behaviour was right; each test pins a mutant.

    The task's age is unreadable at the second read, so the crossing gives no move and nothing writes the mark again.
    """

    def setUp(self):
        super().setUp()
        self.wait(self.actor)
        self.assertEqual(followups.MARK, self.mark())
        self.backend.state['tasks'][self.task]['comments'] = []

    def mark(self):
        [row] = self.rows_for(self.owed(self.carl))
        return row.get('undelivered')

    def test_a_crossing_that_was_not_delivered_keeps_its_mark(self):
        [crossing] = self.service.state['wake_owed_crossings'].values()
        self.assertEqual((True, None), (crossing['active'], crossing.get('delivered')))
        self.assertEqual(followups.MARK, self.mark())

    def test_a_delivery_to_another_recipient_keeps_the_mark(self):
        [(key, crossing)] = self.service.state['wake_owed_crossings'].items()
        hers = key.replace(self.actor, self.ids['olive'])
        self.assertNotEqual(key, hers)
        self.service.state['wake_owed_crossings'][hers] = dict(crossing, recipient=self.ids['olive'],
                                                               delivered='accepted')
        self.assertEqual(followups.MARK, self.mark())


if __name__ == '__main__':
    unittest.main()
