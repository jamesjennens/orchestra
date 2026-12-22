"""Contracts for the overdue recipient wake and private inbox (.665)."""
import importlib
import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path


def implementation(test):
    spec = importlib.util.find_spec('overdue_inbox')
    test.assertIsNotNone(spec, 'overdue inbox implementation is not present')
    return importlib.import_module('overdue_inbox')


class OverdueInboxContracts(unittest.TestCase):
    def test_one_crossing_for_episode_across_repeated_scans_and_threshold_changes(self):
        mod = implementation(self)
        state = {}
        item = {'task': 'p-1', 'source': 'episode-1', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        first = mod.crossings(state, 'p', 'a', [item], 45, complete=True)
        self.assertEqual(1, len(first))
        self.assertEqual(first, mod.crossings(state, 'p', 'a', [item], 60, complete=True))
        self.assertEqual(1, len(state))
        second = dict(item, source='episode-2')
        self.assertNotEqual(first[0]['source'], mod.crossings(state, 'p', 'a', [second], 45, complete=True)[0]['source'])

    def test_ledger_never_reoffers_a_crossed_episode_after_receipt(self):
        import wake_delivery
        mod = implementation(self)
        state = {}
        ledger = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        moves = mod.crossings(state, 'p', 'a', [row], 45, complete=True)
        queue = wake_delivery.Queue(ledger, 100)
        [offer] = queue.observe('p', {'a'}, moves)
        lease = queue.claim(offer['id'], 'carrier')
        self.assertTrue(queue.begin(offer['id'], 'carrier', lease))
        self.assertTrue(queue.result(offer['id'], 'carrier', lease, 'appended'))
        later = wake_delivery.Queue(ledger, 200)
        moves = mod.crossings(state, 'p', 'a', [row], 45, complete=True)
        self.assertEqual([], later.observe('p', {'a'}, moves))
        self.assertEqual(1, len(later.rows))

    def test_complete_disappearance_then_return_starts_a_new_episode(self):
        mod = implementation(self)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        first = mod.crossings(state, 'p', 'a', [row], 45, complete=True)[0]['source']
        mod.crossings(state, 'p', 'a', [], 45, complete=True)
        second = mod.crossings(state, 'p', 'a', [row], 45, complete=True)[0]['source']
        self.assertNotEqual(first, second)

    def test_finished_crossing_history_is_pruned_only_after_receipt_is_gone(self):
        import inspect
        mod = implementation(self)
        self.assertIn('now', inspect.signature(mod.crossings).parameters)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=100)
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=101)
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=90000, retained=lambda *args: True)
        self.assertEqual(1, len(state))
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=90000, retained=lambda *args: False)
        self.assertEqual({}, state)

    def test_same_source_is_same_episode_if_since_is_corrected(self):
        mod = implementation(self)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        first = mod.crossings(state, 'p', 'a', [row], 45, complete=True)[0]['source']
        changed = dict(row, since='2026-01-01T00:01:00Z')
        second = mod.crossings(state, 'p', 'a', [changed], 45, complete=True)[0]['source']
        self.assertEqual(first, second)

    def test_unknown_and_partial_do_not_invent_or_forget_crossings(self):
        mod = implementation(self)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        mod.crossings(state, 'p', 'a', [row], 45, complete=True)
        mod.crossings(state, 'p', 'a', [], 45, complete=False)
        self.assertEqual(1, len(state))
        self.assertEqual([], mod.crossings({}, 'p', 'a', [dict(row, age_seconds=None)], 45, complete=True))
        mod.crossings(state, 'p', 'a', [], 45, complete=True)
        self.assertFalse(any(row['active'] for row in state.values()))

    def test_inbox_is_off_by_default(self):
        mod = implementation(self)
        self.assertFalse(mod.inbox_enabled({}))

    def test_only_task_id_and_age_are_appended_at_0600(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = mod.append_inbox(root, 'p-1', 2700, enabled=True, max_bytes=128)
            self.assertEqual('p-1 2700\n', path.read_text())
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            with self.assertRaises(ValueError):
                mod.append_inbox(root, 'p-1\nINJECTED NOTE', 2700, enabled=True, max_bytes=128)

    def test_inbox_size_cap_cannot_be_disabled_by_configuration(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                mod.append_inbox(Path(temp), 'p-1', 2700, enabled=True, max_bytes=10**12)

    def test_bounded_rotation(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for _ in range(30):
                path = mod.append_inbox(root, 'p-1', 2700, enabled=True, max_bytes=24)
            self.assertLessEqual(path.stat().st_size, 24)
            self.assertLessEqual(sum(p.stat().st_size for p in root.iterdir() if p.is_file()), 48)

    def test_confirmed_append_clears_undelivered(self):
        mod = implementation(self)
        state = {'["p","a","p-1"]': 'no-live-carrier'}
        self.assertEqual('no-live-carrier', mod.undelivered(state, 'p', 'a', 'p-1'))
        self.assertIsNone(mod.undelivered(state, 'p', 'other', 'p-1'))
        mod.delivery_result(state, 'p', 'a', 'p-1', 'appended')
        self.assertIsNone(mod.undelivered(state, 'p', 'a', 'p-1'))

class UnboundRetentionContracts(unittest.TestCase):
    def test_unbound_pending_request_is_bounded_and_can_resume_without_new_identity(self):
        import wake_delivery
        ledger = {}
        move = {'project': 'p', 'recipient': 'a', 'task': 'p-1', 'source': 'episode',
                'reason': 'owed-threshold', 'crossed_at': '2026-12-22T10:45:00Z',
                'observed_at': '2026-12-22T11:00:00Z', 'age_seconds': 3600}
        first = wake_delivery.Queue(ledger, 100)
        [offer] = first.observe('p', {'a'}, [move])
        later = wake_delivery.Queue(ledger, 100 + wake_delivery.RECEIPT_RETENTION_SECONDS)
        later.withdraw_unbound(set())
        self.assertEqual('withdrawn', later.rows[offer['id']]['state'])
        resumed = wake_delivery.Queue(ledger, later.now + 1)
        [again] = resumed.observe('p', {'a'}, [move])
        self.assertEqual(offer['id'], again['id'])

if __name__ == '__main__':
    unittest.main()
