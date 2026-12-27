"""Gap tests closing baseline mutation survivors in overdue_inbox.py."""
from datetime import datetime, timezone
import os
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
TESTS = KIT / 'tests'
for entry in (str(KIT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import overdue_inbox as mod  # noqa: E402
from fixture_posix_665 import POSIX_INBOX  # noqa: E402


class OverdueInboxGapTests(unittest.TestCase):
    def test_crossings_respect_threshold_endpoints_retention_and_delivered_flag(self):
        t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        now_min = int(t0.timestamp()) + 60
        item_min = {'task': 'proj-1', 'source': 'ep-1', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 60}
        state_min = {}
        try:
            moves_min = mod.crossings(state_min, 'proj', 'actor-a', [item_min], 1, complete=True, now=now_min)
        except ValueError as exc:
            self.fail('minimum threshold 1 was unexpectedly refused: %s' % exc)
        self.assertEqual(1, len(moves_min))

        # Already-delivered active crossing must not be re-emitted.
        for rec in state_min.values():
            rec['delivered'] = True
        self.assertEqual([], mod.crossings(state_min, 'proj', 'actor-a', [item_min], 1, complete=True, now=now_min))

        # Exact upper threshold endpoint 10080 minutes (7 days).
        now_max = int(t0.timestamp()) + 10080 * 60
        item_max = {'task': 'proj-2', 'source': 'ep-2', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 10080 * 60}
        state_max = {}
        try:
            moves_max = mod.crossings(state_max, 'proj', 'actor-a', [item_max], 10080, complete=True, now=now_max)
        except ValueError as exc:
            self.fail('maximum threshold 10080 was unexpectedly refused: %s' % exc)
        self.assertEqual(1, len(moves_max))

        # An ended crossing is remembered for a while (a delivered move is not offered again
        # for the same move) and is pruned once it is old and nothing retains it.
        mod.crossings(state_max, 'proj', 'actor-a', [], 10080, complete=True, now=now_max + 10)
        self.assertEqual(1, len(state_max))
        mod.crossings(state_max, 'proj', 'actor-a', [], 10080, complete=True,
                      now=now_max + 3600, retained=lambda *_: False)
        self.assertEqual(1, len(state_max))
        mod.crossings(state_max, 'proj', 'actor-a', [], 10080, complete=True,
                      now=now_max + 10 + 3 * 86400, retained=lambda *_: False)
        self.assertEqual({}, state_max)

    def test_crossings_preserve_active_episodes_across_zero_age_and_uncertain_rows(self):
        t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        now = int(t0.timestamp()) + 3600
        state = {}
        item = {'task': 'proj-1', 'source': 'ep-1', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 3600}
        first = mod.crossings(state, 'proj', 'actor-a', [item], 45, complete=True, now=now)
        self.assertEqual(1, len(first))

        # An active undelivered crossing still reports when a subsequent scan carries age_seconds == 0.
        zero_age = dict(item, age_seconds=0)
        second = mod.crossings(state, 'proj', 'actor-a', [zero_age], 45, complete=True, now=now)
        self.assertEqual(1, len(second))
        self.assertEqual(first[0]['source'], second[0]['source'])

        # An uncertain row for the same task must not retire its active crossing.
        uncertain = {'task': 'proj-1', 'source': 'ep-1', 'since': 'not-a-timestamp', 'age_seconds': None}
        mod.crossings(state, 'proj', 'actor-a', [uncertain], 45, complete=True, now=now + 60)
        self.assertTrue(all(rec['active'] for rec in state.values()))

    def test_inbox_gates_require_exact_true_enabled_exact_size_rotation_and_owed_reason(self):
        for non_true in (1, 'true', 'yes', [True], False, None):
            with self.subTest(enabled=non_true):
                self.assertFalse(mod.inbox_enabled({'enabled': non_true}))
        self.assertTrue(mod.inbox_enabled({'enabled': True}))

        if not POSIX_INBOX:
            self.skipTest('the private inbox file carrier is POSIX-only')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'box'
            root.mkdir(mode=0o700)
            with self.assertRaises(mod.InboxUnavailable):
                mod.append_inbox(root, 'proj-1', 60, enabled=False)
            self.assertFalse((root / 'inbox').exists())

            # Writing a line whose total size equals max_bytes exactly must NOT rotate.
            line_len = len(b'proj-1 60\n')
            inbox_path = mod.append_inbox(root, 'proj-1', 60, enabled=True, max_bytes=line_len)
            self.assertEqual(b'proj-1 60\n', inbox_path.read_bytes())
            self.assertFalse((root / 'inbox.1').exists())

            reg_dir = Path(tmp) / 'reg'
            reg_dir.mkdir(mode=0o700)
            adapter = mod.Inbox({'actor-a': {'uid': os.getuid(), 'path': str(root)}}, registry_dir=str(reg_dir))
            verdict = adapter.deliver_offer({
                'recipient': 'actor-a',
                'unix_uid': os.getuid(),
                'reason': 'assignment',
                'task': 'proj-1',
                'age_seconds': 3600,
            })
            self.assertEqual('unsupported', verdict)

    def test_delivery_result_and_inactive_require_matching_state_and_result(self):
        state = {
            '["proj","actor-a","proj-1"]': 'enrollment-ended',
            '["proj","actor-a","proj-2"]': 'no-live-carrier',
        }
        mod.delivery_result(state, 'proj', 'actor-a', 'proj-1', 'accepted')
        self.assertEqual('enrollment-ended', mod.undelivered(state, 'proj', 'actor-a', 'proj-1'))
        mod.delivery_result(state, 'proj', 'actor-a', 'proj-2', 'accepted')
        self.assertIsNone(mod.undelivered(state, 'proj', 'actor-a', 'proj-2'))

        rows_mismatch = {
            'r1': {'id': 'r1', 'project': 'proj', 'recipient': 'actor-a', 'task': 'proj-1',
                   'state': 'inactive', 'result': 'error', 'finished_at': 10},
        }
        self.assertFalse(mod.inactive(rows_mismatch, 'proj', 'actor-a', 'proj-1'))
        rows_match = {
            'r1': {'id': 'r1', 'project': 'proj', 'recipient': 'actor-a', 'task': 'proj-1',
                   'state': 'inactive', 'result': 'inactive', 'finished_at': 10},
        }
        self.assertTrue(mod.inactive(rows_match, 'proj', 'actor-a', 'proj-1'))


if __name__ == '__main__':
    unittest.main()
