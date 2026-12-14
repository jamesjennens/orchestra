"""kittrial-5bb.596 r4 S1: snapshot_index must not duplicate an event row with repeated parent-child deps.

snapshot() without an index uses any(), appending the event row once; snapshot(index=...) must agree.
"""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import briefing  # noqa: E402


class SnapshotIndexDuplicateParentTests(unittest.TestCase):
    def rows(self):
        return [
            {'id': 't-1', 'title': 'Task one', 'issue_type': 'task', 'status': 'open',
             'assignee': 'alice/session', 'labels': [], 'comments': [], 'dependencies': []},
            {'id': 'ev-1', 'title': 'State change', 'issue_type': 'event', 'status': 'open',
             'assignee': None, 'labels': [], 'comments': [], 'created_by': 'alice/session',
             'created_at': '2026-09-15T10:00:00Z', 'description': 'Moved to in progress.',
             'dependencies': [{'issue_id': 'ev-1', 'depends_on_id': 't-1', 'type': 'parent-child'},
                              {'issue_id': 'ev-1', 'depends_on_id': 't-1', 'type': 'parent-child'}]},
        ]

    def test_snapshot_with_and_without_the_index_are_equal(self):
        data = self.rows()
        plain = briefing.snapshot(data, 'p', 't-1')
        indexed = briefing.snapshot(data, 'p', 't-1', index=briefing.snapshot_index(data))
        self.assertEqual(plain, indexed)
        self.assertEqual(1, sum(1 for entry in indexed['entries'] if entry['entry_id'] == 'ev-1'))
        # snapshot_index appends the event row once per parent, not once per dependency.
        self.assertEqual(1, len(briefing.snapshot_index(data)['events_by_parent']['t-1']))


if __name__ == '__main__':
    unittest.main()
