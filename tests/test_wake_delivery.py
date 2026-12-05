"""Durable recipient wakes and prompt-safe local adapters."""
import copy
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import wake_delivery as wake


PROJECT = 'project'
RECIPIENT = 'agent_canonical'
LANE = 'carrier-for-account'
NOW = 1700000000
MOVE = {'project': PROJECT, 'recipient': RECIPIENT, 'task': 'project-1',
        'source': 'record-1', 'reason': 'review-verdict', 'due_at': None}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.queue = wake.Queue(self.state, NOW)
        self.request_id = self.queue.observe(PROJECT, {RECIPIENT}, [MOVE])[0]['id']

    def test_restart_preserves_pending_and_idempotent_claim(self):
        restored = wake.Queue(copy.deepcopy(self.state), NOW + 1)
        [offer] = restored.observe(PROJECT, {RECIPIENT}, [MOVE])
        self.assertEqual(self.request_id, offer['id'])
        self.assertEqual(1, len(restored.rows))
        original = restored.claim(self.request_id, LANE)
        replay = restored.claim(self.request_id, LANE)
        self.assertEqual(original, replay)
        self.assertIsNone(restored.claim(self.request_id, 'other-carrier'))

    def test_withdraw_before_invoking_adapter_on_reassignment_or_loss_of_authority(self):
        for still_assigned in (False, True):
            with self.subTest(still_assigned=still_assigned):
                queue = wake.Queue(copy.deepcopy(self.state), NOW + 1)
                lease = queue.claim(self.request_id, LANE)
                queue.observe(PROJECT, {RECIPIENT}, [MOVE] if still_assigned else [],
                              allowed={RECIPIENT} if not still_assigned else set())
                self.assertFalse(queue.begin(self.request_id, LANE, lease))
                self.assertEqual('withdrawn', queue.rows[self.request_id]['state'])

    def test_only_one_delivery_begin_and_first_write_is_separate(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        self.assertFalse(self.queue.begin(self.request_id, LANE, lease))
        self.queue.result(self.request_id, LANE, lease, 'accepted')
        self.assertIsNone(self.queue.rows[self.request_id].get('first_write_at'))
        later = wake.Queue(self.state, NOW + 5)
        later.activity(PROJECT, 'other-actor', MOVE['task'])
        self.assertIsNone(later.rows[self.request_id].get('first_write_at'))
        later.activity(PROJECT, RECIPIENT, MOVE['task'])
        self.assertEqual(NOW + 5, later.rows[self.request_id]['first_write_at'])
        [receipt] = later.receipts(PROJECT, {RECIPIENT})
        self.assertEqual((NOW, NOW + 5), (receipt['accepted_at'], receipt['first_write_at']))
        self.assertEqual([], later.receipts(PROJECT, {'other-actor'}))

    def test_inactive_has_one_owner_action_across_replay_and_restart(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        self.queue.result(self.request_id, LANE, lease, 'inactive')
        later = wake.Queue(self.state, NOW + 5)
        self.assertTrue(later.result(self.request_id, LANE, lease, 'inactive'))
        [entry] = later.attention(PROJECT, {RECIPIENT})
        self.assertEqual(self.request_id, entry['owner_action']['key'])
        self.assertEqual('pending', entry['owner_action']['state'])
        later.observe(PROJECT, {RECIPIENT}, [])
        self.assertEqual([], later.attention(PROJECT, {RECIPIENT}))

    def test_disconnected_receiver_and_missing_first_write_are_visible(self):
        [pending] = wake.Queue(self.state, NOW + wake.CARRIER_WINDOW + 1).attention(PROJECT, {RECIPIENT})
        self.assertEqual('carrier-disconnected', pending['issue'])
        lease = self.queue.claim(self.request_id, LANE)
        self.queue.begin(self.request_id, LANE, lease)
        self.queue.result(self.request_id, LANE, lease, 'accepted')
        [miss] = wake.Queue(self.state, NOW + wake.FIRST_WRITE_WINDOW + 1).attention(PROJECT, {RECIPIENT})
        self.assertEqual('first-write-missing', miss['issue'])

    def test_expired_sending_lease_persists_unknown_outcome_and_refuses_late_success(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        later = wake.Queue(self.state, NOW + wake.LEASE_SECONDS)
        self.assertEqual([], later.observe(PROJECT, {RECIPIENT}, [MOVE]))
        [issue] = later.attention(PROJECT, {RECIPIENT})
        self.assertEqual(('failed', 'delivery-outcome-unknown'), (issue['state'], issue['issue']))
        self.assertFalse(later.result(self.request_id, LANE, lease, 'accepted'))
        self.assertEqual([issue], later.attention(PROJECT, {RECIPIENT}))
        self.assertEqual([], later.receipts(PROJECT, {RECIPIENT}))

    def test_busy_offer_waits_fifteen_then_thirty_seconds_before_reclaim(self):
        now = NOW
        for delay in (15, 30):
            with self.subTest(delay=delay):
                queue = wake.Queue(self.state, now)
                lease = queue.claim(self.request_id, LANE)
                self.assertIsNotNone(lease)
                self.assertTrue(queue.begin(self.request_id, LANE, lease))
                self.assertTrue(queue.result(self.request_id, LANE, lease, 'busy'))
                too_soon = wake.Queue(self.state, now + delay - 1)
                self.assertEqual([], too_soon.observe(PROJECT, {RECIPIENT}, [MOVE]))
                self.assertIsNone(too_soon.claim(self.request_id, LANE))
                now += delay
                [offer] = wake.Queue(self.state, now).observe(PROJECT, {RECIPIENT}, [MOVE])
                self.assertEqual(self.request_id, offer['id'])

    def test_third_busy_attempt_is_terminal(self):
        for offset in (0, 15, 45):
            queue = wake.Queue(self.state, NOW + offset)
            lease = queue.claim(self.request_id, LANE)
            self.assertIsNotNone(lease)
            self.assertTrue(queue.begin(self.request_id, LANE, lease))
            self.assertTrue(queue.result(self.request_id, LANE, lease, 'busy'))
        [issue] = queue.attention(PROJECT, {RECIPIENT})
        self.assertEqual(('failed', 'busy'), (issue['state'], issue['issue']))
        self.assertIsNone(wake.Queue(self.state, NOW + 200).claim(self.request_id, LANE))

    def test_withdrawn_receipts_do_not_use_the_active_request_quota(self):
        next_move = dict(MOVE, source='record-2')
        with mock.patch.object(wake, 'MAX_REQUESTS', 1):
            [offer] = self.queue.observe(PROJECT, {RECIPIENT}, [next_move])
        self.assertNotEqual(offer['id'], self.request_id)
        self.assertEqual('withdrawn', self.queue.rows[self.request_id]['state'])

    def test_request_quota_is_independent_per_recipient_and_project(self):
        with mock.patch.object(wake, 'MAX_REQUESTS', 1):
            blocked = dict(MOVE, source='second-move-for-same-actor')
            another = dict(MOVE, recipient='other-actor', source='other-move')
            offers = self.queue.observe(PROJECT, {RECIPIENT, 'other-actor'}, [MOVE, blocked, another])
            self.assertEqual({RECIPIENT, 'other-actor'}, {offer['recipient'] for offer in offers})
            self.assertNotIn(blocked['source'], {row['source'] for row in self.queue.rows.values()})
            move = dict(MOVE, project='second', task='second-1')
            [offer] = self.queue.observe('second', {RECIPIENT}, [move])
        self.assertEqual('second', offer['project'])
        self.assertIn(self.request_id, self.queue.rows)

    def test_expired_sending_lease_frees_quota_in_the_same_scan(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        later = wake.Queue(self.state, NOW + wake.LEASE_SECONDS)
        next_move = dict(MOVE, source='second-move-for-same-actor')
        with mock.patch.object(wake, 'MAX_REQUESTS', 1):
            [offer] = later.observe(PROJECT, {RECIPIENT}, [next_move, MOVE])
        self.assertEqual(next_move['source'], later.rows[offer['id']]['source'])
        self.assertEqual('delivery-outcome-unknown', later.rows[self.request_id]['issue'])

    def test_heartbeat_writes_once_per_idle_interval(self):
        key = wake.identity(PROJECT, RECIPIENT, 'heartbeat', None, 'carrier')
        self.queue.heartbeat(PROJECT, RECIPIENT)
        self.assertEqual(NOW, self.queue.heartbeats[key])
        early = wake.Queue(self.state, NOW + wake.IDLE_POLL_SECONDS - 1)
        early.heartbeat(PROJECT, RECIPIENT)
        self.assertFalse(early.changed)
        self.assertEqual(NOW, early.heartbeats[key])
        due = wake.Queue(self.state, NOW + wake.IDLE_POLL_SECONDS)
        due.heartbeat(PROJECT, RECIPIENT)
        self.assertTrue(due.changed)
        self.assertEqual(NOW + wake.IDLE_POLL_SECONDS, due.heartbeats[key])

    def test_old_receipts_are_pruned_across_projects_without_reoffering_a_terminal_move(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        self.assertTrue(self.queue.result(self.request_id, LANE, lease, 'accepted'))
        other_move = dict(MOVE, project='second', task='second-1')
        [other] = self.queue.observe('second', {RECIPIENT}, [other_move])
        self.queue.observe('second', {RECIPIENT}, [])
        later = wake.Queue(self.state, NOW + 86401)
        later.withdraw_unbound({(PROJECT, RECIPIENT), ('second', RECIPIENT)})
        self.assertNotIn(self.request_id, later.rows)
        self.assertNotIn(other['id'], later.rows)
        self.assertEqual([], later.observe(PROJECT, {RECIPIENT}, [MOVE]))
        next_move = dict(MOVE, source='next-move')
        [new] = later.observe(PROJECT, {RECIPIENT}, [next_move])
        self.assertNotEqual(self.request_id, new['id'])

    def test_a_reclaimed_retry_cannot_report_before_begin(self):
        first = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, first))
        self.assertTrue(self.queue.result(self.request_id, LANE, first, 'busy'))
        self.assertTrue(self.queue.result(self.request_id, LANE, first, 'busy'))
        later = wake.Queue(self.state, NOW + 15)
        second = later.claim(self.request_id, LANE)
        self.assertNotEqual(first, second)
        self.assertFalse(later.result(self.request_id, LANE, second, 'busy'))
        self.assertTrue(later.begin(self.request_id, LANE, second))
        self.assertTrue(later.result(self.request_id, LANE, second, 'accepted'))

    def test_result_is_bound_to_the_carrier_that_began_the_lease(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        self.assertFalse(self.queue.result(self.request_id, 'other-carrier', lease, 'accepted'))
        self.assertTrue(self.queue.result(self.request_id, LANE, lease, 'accepted'))

    def test_an_expired_unbegun_lease_cannot_replay_the_previous_attempts_result(self):
        original = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, original))
        self.assertTrue(self.queue.result(self.request_id, LANE, original, 'busy'))
        retry = wake.Queue(self.state, NOW + 15)
        unbegun = retry.claim(self.request_id, LANE)
        expired = wake.Queue(self.state, NOW + 15 + wake.LEASE_SECONDS)
        expired.observe(PROJECT, {RECIPIENT}, [MOVE])
        self.assertEqual('pending', expired.rows[self.request_id]['state'])
        self.assertFalse(expired.result(self.request_id, LANE, unbegun, 'busy'))

    def test_an_old_terminal_receipt_keeps_its_exact_replay(self):
        lease = self.queue.claim(self.request_id, LANE)
        self.assertTrue(self.queue.begin(self.request_id, LANE, lease))
        self.assertTrue(self.queue.result(self.request_id, LANE, lease, 'accepted'))
        self.queue.rows[self.request_id].pop('reported_lease', None)
        restored = wake.Queue(copy.deepcopy(self.state), NOW + 60)
        self.assertTrue(restored.result(self.request_id, LANE, lease, 'accepted'))
        self.assertFalse(restored.result(self.request_id, LANE, lease, 'busy'))

    def test_overdue_boundary_is_distinct_and_repeated_reads_keep_both_ids(self):
        move = dict(MOVE, due_at='2023-11-14T22:13:21Z')
        [active] = self.queue.observe(PROJECT, {RECIPIENT}, [move])
        self.assertEqual(self.request_id, active['id'])
        after_due = wake.Queue(self.state, NOW + 2)
        pair = after_due.observe(PROJECT, {RECIPIENT}, [move])
        self.assertEqual({'overdue', 'review-verdict'}, {item['reason'] for item in pair})
        self.assertEqual(pair, after_due.observe(PROJECT, {RECIPIENT}, [move]))


class AdapterTests(unittest.TestCase):
    def test_foreground_paces_an_idle_feed_to_the_kit_wait_interval(self):
        from tools.wake_carrier import foreground
        from waiting import DEFAULT_INTERVAL

        def request(method, path, body=None):
            self.assertEqual('GET', method)
            return {'cursor': 'idle', 'items': [], 'poll_after': DEFAULT_INTERVAL}

        carrier = wake.Carrier(request, PROJECT, {})
        sleep = mock.Mock(side_effect=InterruptedError)
        with self.assertRaises(InterruptedError):
            foreground(carrier, sleep=sleep)
        sleep.assert_called_once_with(DEFAULT_INTERVAL)

    def test_exact_desktop_ids_route_even_when_display_names_overlap(self):
        seen = []
        adapter = wake.Desktop({'agent_a': 'local_first', 'agent_b': 'local_second'},
                               lambda target, signal, key: seen.append((target, signal, key)) or 'accepted',
                               lambda session: 'active')
        self.assertEqual('accepted', adapter.deliver('agent_b', 'wake-1'))
        self.assertEqual([('local_second', wake.RESUME_SIGNAL, 'wake-1')], seen)
        self.assertEqual('unsupported', adapter.deliver('same-display-name', 'wake-2'))
        self.assertEqual(1, len(seen))

    def test_busy_or_changed_prompt_cannot_run_resume(self):
        events = []
        adapter = wake.ParkedLane(RECIPIENT, lambda: None, lambda lease, signal: events.append((lease, signal)))
        self.assertEqual('busy', adapter.deliver(RECIPIENT, self.id()))
        adapter = wake.ParkedLane(RECIPIENT, lambda: 'idle-lease', lambda lease, signal: False)
        self.assertEqual('busy', adapter.deliver(RECIPIENT, self.id()))
        self.assertEqual([], events)

    def test_parked_runner_refuses_another_enrolled_actor_before_touching_its_prompt(self):
        adapter = wake.ParkedLane(RECIPIENT, self.fail, self.fail)
        self.assertEqual('unsupported', adapter.deliver('another-enrolled-actor', self.id()))

    def test_withdrawn_claim_or_begin_never_calls_the_sender(self):
        from http_client import HttpApiError
        for withdrawn in ('claim', 'begin'):
            with self.subTest(withdrawn=withdrawn):
                calls = []
                def request(method, path, body=None):
                    if method == 'GET':
                        return {'cursor': 'opaque', 'items': [
                            {'id': 'wake-' + 'a' * 64, 'kind': 'desktop', 'recipient': RECIPIENT}
                        ]}
                    step = path.rsplit('/', 1)[1]
                    calls.append(step)
                    if step == withdrawn:
                        raise HttpApiError(409, 'conflict', 'withdrawn')
                    return {'lease': 'a' * 32, 'deliver': True}
                adapter = wake.Desktop({RECIPIENT: 'local_test'}, self.fail, lambda session: 'active')
                wake.Carrier(request, PROJECT, {'desktop': adapter}).pass_once()
                self.assertEqual(['claim', 'begin'] if withdrawn == 'begin' else ['claim'], calls)


@unittest.skipUnless(os.name == 'posix', 'Wake carrier file checks require POSIX')
class CarrierLockTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'carrier.lock'

    def test_creates_a_private_regular_lock_and_reuses_it_after_release(self):
        from tools.wake_carrier import Refused, carrier_lock
        with mock.patch('tools.wake_carrier.os.open', wraps=os.open) as opened:
            with carrier_lock(self.path):
                self.assertEqual(0o600, stat.S_IMODE(self.path.stat().st_mode))
                path, flags, mode = opened.call_args.args
                self.assertEqual(self.path, path)
                required = os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR
                self.assertEqual(required, flags & required)
                self.assertEqual(0o600, mode)
                with self.assertRaises(Refused), carrier_lock(self.path):
                    self.fail('Two open descriptions acquired the same carrier lock')
        with carrier_lock(self.path):
            self.assertTrue(self.path.is_file())

    def test_refuses_a_symlink_without_creating_its_target(self):
        from tools.wake_carrier import Refused, carrier_lock
        target = self.path.with_name('unused')
        self.path.symlink_to(target)
        with self.assertRaises(Refused), carrier_lock(self.path):
            self.fail('A symlink was locked')
        self.assertFalse(target.exists())

    def test_refuses_a_fifo(self):
        from tools.wake_carrier import Refused, carrier_lock
        os.mkfifo(self.path, 0o600)
        with self.assertRaises(Refused), carrier_lock(self.path):
            self.fail('A FIFO was locked')

    def test_refuses_an_open_descriptor_reported_as_nonregular(self):
        from tools.wake_carrier import Refused, carrier_lock
        self.path.touch(mode=0o600)
        with mock.patch('tools.wake_carrier.stat.S_ISREG', return_value=False):
            with self.assertRaises(Refused), carrier_lock(self.path):
                self.fail('A descriptor reported as nonregular was locked')

    def test_refuses_a_file_with_a_different_descriptor_owner(self):
        from tools.wake_carrier import Refused, carrier_lock
        self.path.touch(mode=0o600)
        owner = self.path.stat().st_uid
        with mock.patch('tools.wake_carrier.os.getuid', return_value=owner + 1):
            with self.assertRaises(Refused), carrier_lock(self.path):
                self.fail('A foreign-owned descriptor was locked')
