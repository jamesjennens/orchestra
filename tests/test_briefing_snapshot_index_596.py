"""kittrial-5bb.596 r4 S1: snapshot_index must not duplicate an event row with repeated parent-child deps.

snapshot() without an index uses any(), appending the event row once; snapshot(index=...) must agree.
Also pins the merge of kittrial-5bb.529: record comments and record-anchor event rows stay hidden on
both the indexed and unindexed snapshot paths.
"""
import json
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

    def test_record_comment_and_anchor_event_rows_are_hidden_on_both_snapshot_paths(self):
        record = 'Kind: reference-entry-v1\n{"key": "secret.event"}'
        anchor_record = 'Kind: reference-entry-v1\n{"key": "secret.anchor"}'
        data = [
            {'id': 't-1', 'title': 'Task one', 'issue_type': 'task', 'status': 'open',
             'assignee': 'alice/session', 'labels': [], 'dependencies': [],
             'comments': [
                 {'id': '1', 'author': 'alice/session',
                  'created_at': '2026-09-15T10:00:00Z', 'text': 'visible task comment'},
                 {'id': '4', 'author': 'alice/session',
                  'created_at': '2026-09-15T10:00:01Z', 'text': 'Kind: reference-entry-v1\n{"key": "secret.task"}'},
             ]},
            {'id': 'ev-visible', 'title': 'State change', 'issue_type': 'event', 'status': 'open',
             'assignee': None, 'labels': [], 'created_by': 'alice/session',
             'created_at': '2026-09-15T10:00:02Z', 'description': 'Moved to in progress.',
             'dependencies': [{'issue_id': 'ev-visible', 'depends_on_id': 't-1', 'type': 'parent-child'}],
             'comments': [
                 {'id': '10', 'author': 'alice/session',
                  'created_at': '2026-09-15T10:00:03Z', 'text': record},
                 {'id': '11', 'author': 'alice/session',
                  'created_at': '2026-09-15T10:00:04Z', 'text': 'visible event comment'},
             ]},
            {'id': 'ev-anchor', 'title': 'Hidden record anchor event', 'issue_type': 'event',
             'status': 'open', 'assignee': None, 'labels': ['reference'],
             'created_by': 'alice/session', 'created_at': '2026-09-15T10:00:05Z',
             'description': 'anchor-description-secret',
             'dependencies': [{'issue_id': 'ev-anchor', 'depends_on_id': 't-1', 'type': 'parent-child'}],
             'comments': [
                 {'id': '2', 'author': 'alice/session',
                  'created_at': '2026-09-15T10:00:06Z', 'text': anchor_record},
                 {'id': '3', 'author': 'alice/session',
                  'created_at': '2026-09-15T10:00:07Z', 'text': 'ordinary comment inside child anchor row'},
             ]},
        ]
        for normalize_ids in (False, True):
            with self.subTest(normalize_ids=normalize_ids):
                plain = briefing.snapshot(data, 'p', 't-1', normalize_ids=normalize_ids)
                indexed = briefing.snapshot(data, 'p', 't-1', normalize_ids=normalize_ids,
                                             index=briefing.snapshot_index(data))
                self.assertEqual(plain, indexed)
                for snap in (plain, indexed):
                    rendered = json.dumps(snap, ensure_ascii=False)
                    ids = [entry['entry_id'] for entry in snap['entries']]
                    self.assertIn('t-1-c1', ids)
                    self.assertNotIn('t-1-c4', ids)
                    self.assertIn('ev-visible-c11', ids)
                    self.assertNotIn('ev-anchor', ids)
                    self.assertNotIn('ev-anchor-c2', ids)
                    self.assertNotIn('ev-anchor-c3', ids)
                    self.assertNotIn('secret.task', rendered)
                    self.assertNotIn('secret.event', rendered)
                    self.assertNotIn('secret.anchor', rendered)
                    self.assertNotIn('anchor-description-secret', rendered)
                    self.assertIn('visible task comment', rendered)
                    self.assertIn('visible event comment', rendered)


if __name__ == '__main__':
    unittest.main()
