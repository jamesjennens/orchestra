"""kittrial-3czk: a damaged ``wake_enrollments`` block on every route and reader, not only on attention.

Two people hold a parked enrollment and one offered wake each: carl, who calls, and olive. Each cell of the table puts
one damage into the stored state, makes one request as carl or his carrier, and compares the stored block and the
stored requests, in memory and in the file, before and after.
"""
import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import http_authority
import test_inbox_switch_on_p1oo as p1oo
import test_owed_r2_664 as native
import test_wake_followups as followups
import wake_delivery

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
        no_uid = dict(both[self.own_key], kind='inbox')
        return [(repr(block), block, False) for block in ([1], 'x', 5, [], '', 0, None)] + [
            ('own entry {}', {self.own_key: {}}, False),
            ('own entry 5', {self.own_key: 5}, False),
            ('own inbox entry without unix_uid', {self.own_key: no_uid}, False),
            ('own entry {} beside a sound one of another owner', dict(both, **{self.own_key: {}}), False),
            ("another owner's entry {} beside the own sound one", dict(both, **{self.her_key: {}}), True)]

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
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual(ERROR, answer.data.get('wake_error'), answer.data)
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
        self.damage(dict(self.beside(), gone=gone))
        self.assert_incomplete(self.read())
        self.assertEqual(dict(self.beside(), gone=gone), self.saved(('wake_enrollments',))['wake_enrollments'])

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


class SoundStoreIsUnchanged(DamagedStore):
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
    """Every reader of the block judges it with ``wake_delivery.sound_enrollment``."""

    def attempt(self, call):
        try:
            return call()
        except Exception as error:
            self.fail('raised %r' % error)

    def test_live_enrollments_hold_only_sound_entries(self):
        def check(block, readable):
            live = self.attempt(self.service.live_wake_enrollments)
            sound = {key: entry for key, entry in (block.items() if isinstance(block, dict) else ())
                     if wake_delivery.sound_enrollment(entry)}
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
        for block in ([1], 'x', 5, [], '', 0, None, {self.key: {}}, {self.key: 5}, {self.key: no_uid}):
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
                view = self.backend.owed_for_wake('alpha', now, self.ids['carl'], self.sound[self.key])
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
