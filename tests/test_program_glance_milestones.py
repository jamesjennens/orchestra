"""kittrial-5bb.650.5 slice S3 (PLAN-6505 section 3.1, ruling B2 option A): milestones in the glance view.

A milestone is an open epic whose description carries one whole line ``Target: YYYY-MM-DD``. The line is read as
the decision lines are (``program_decisions.lines``): anywhere in the description, at most once; a line that starts
with the label but does not read exactly is flagged, and a date is never guessed from it.
"""
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
import program_view

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
FIELDS = {'id', 'title', 'target', 'target_state', 'updated_at', 'children_open', 'children_total', 'overdue'}


def needed(name):
    found = getattr(program_view, name, None)
    if found is None:
        raise AssertionError('program_view.%s is not there' % name)
    return found


def milestones(rows, now=NOW):
    return needed('glance_milestones')(rows, now)


def row(rid, description='', issue_type='epic', status='open', parent=None, title=None):
    found = {'id': rid, 'title': title or 'Title of %s' % rid, 'issue_type': issue_type, 'status': status,
             'description': description, 'labels': [], 'comments': [], 'dependencies': [],
             'created_at': '2026-12-01T00:00:00Z', 'updated_at': '2026-12-0%dT00:00:00Z' % (1 + len(rid) % 9)}
    if parent:
        found['dependencies'] = [{'issue_id': rid, 'depends_on_id': parent, 'type': 'parent-child'}]
    return found


class MilestoneTests(unittest.TestCase):

    def test_open_milestones_are_open_epics_with_a_target_line(self):
        rows = [row('m1', 'Plans first.\nTarget: 2026-12-30\nThen the rest.'),
                row('m2', 'Target: 2026-12-30', status='closed'),
                row('m3', 'No target line here; target is the end of the month.'),
                row('m4', 'Target: 2026-12-30', issue_type='task'),
                row('m5', 'Target: 2027-01-15', status='in_progress'),
                row('m6', 'Target: 2027-01-20', status='blocked')]
        found = milestones(rows)
        self.assertEqual(['m1', 'm5', 'm6'], [item['id'] for item in found['items']])
        self.assertEqual(('ok', 3), (found['state'], found['total']))
        first = found['items'][0]
        self.assertEqual(FIELDS, set(first))
        self.assertEqual(('2026-12-30', 'ok', rows[0]['updated_at'], 'Title of m1'),
                         (first['target'], first['target_state'], first['updated_at'], first['title']))

    def test_a_target_line_that_does_not_read_is_flagged_never_guessed(self):
        bad = ['Target: 2026-13-01', 'Target: 2026-02-30', 'Target: 12/30/2026', 'Target:2026-12-30',
               'Target: 2026-12-30 (soft)', 'Target: 2026-12-30\nTarget: 2027-01-02', 'Target:  2026-12-30',
               'Target: 26-12-30', 'Target: 2026-12-30 ']
        rows = [row('b%d' % i, text) for i, text in enumerate(bad)]
        found = milestones(rows)
        self.assertEqual(len(bad), found['total'])
        for item in found['items']:
            self.assertEqual(('unreadable', None, False), (item['target_state'], item['target'], item['overdue']),
                             item)
        # Prose about a target is no line at all, and a CRLF line reads as the decision lines do.
        self.assertEqual(0, milestones([row('p', 'The target: end of December.\ntarget: 2026-12-30')])['total'])
        crlf = milestones([row('c', 'Intro\r\nTarget: 2026-12-30\r\n')])['items'][0]
        self.assertEqual(('2026-12-30', 'ok'), (crlf['target'], crlf['target_state']))

    def test_children_are_counted_from_parent_links(self):
        rows = [row('m1', 'Target: 2026-12-30'),
                row('c1', issue_type='task', parent='m1'),
                row('c2', issue_type='task', status='closed', parent='m1'),
                row('c3', issue_type='bug', status='in_progress', parent='m1'),
                row('e1', issue_type='event', parent='m1'),
                row('c4', issue_type='task', parent='other'),
                row('c5', 'Target: 2027-01-05', issue_type='epic', parent='m1')]
        found = {item['id']: item for item in milestones(rows)['items']}
        self.assertEqual((3, 4), (found['m1']['children_open'], found['m1']['children_total']))
        self.assertEqual('2027-01-05', found['c5']['target'])      # a child may carry its own Target: line

    def test_a_target_before_today_is_overdue_and_today_is_not(self):
        rows = [row('late', 'Target: 2026-12-21'), row('today', 'Target: 2026-12-22'),
                row('ahead', 'Target: 2026-12-23')]
        found = {item['id']: item['overdue'] for item in milestones(rows)['items']}
        self.assertEqual({'late': True, 'today': False, 'ahead': False}, found)

    def test_nearest_target_first_unreadable_last_five_rows_and_a_whole_total(self):
        rows = [row('m%d' % i, 'Target: 2027-01-%02d' % (20 - i)) for i in range(7)]
        rows.append(row('bad', 'Target: soon'))
        found = milestones(rows)
        self.assertEqual(8, found['total'])
        self.assertEqual(['m6', 'm5', 'm4', 'm3', 'm2'], [item['id'] for item in found['items']])
        self.assertEqual(5, program_view.GLANCE_ROWS_MAX)
        found = milestones([row('bad', 'Target: soon'), row('m1', 'Target: 2027-01-01')])
        self.assertEqual(['m1', 'bad'], [item['id'] for item in found['items']])

    def test_the_title_is_cut_and_nothing_else_of_the_row_is_shown(self):
        epic = row('m1', 'Secret description words\nTarget: 2026-12-30', title='x' * 300)
        found = milestones([epic])
        self.assertEqual(200, len(found['items'][0]['title']))
        self.assertNotIn('Secret description words', json.dumps(found))

    def test_the_same_rows_and_moment_give_the_same_bytes(self):
        rows = [row('m1', 'Target: 2026-12-30'), row('c1', issue_type='task', parent='m1')]
        self.assertEqual(json.dumps(milestones(rows), sort_keys=True), json.dumps(milestones(rows), sort_keys=True))

    def test_no_milestone_is_an_empty_list_not_an_error(self):
        self.assertEqual({'state': 'ok', 'total': 0, 'items': []}, milestones([row('t', issue_type='task')]))

    def test_an_internal_row_is_no_milestone_and_no_child(self):
        # r2, A-04: the task routes' ordinary-task rule (no merge slot, no record anchor) before the fold.
        import reserved_comments
        anchor = row('m8', 'Target: 2026-12-28')
        anchor['labels'] = ['reference']
        anchor['comments'] = [{'id': 'c-m8', 'text': reserved_comments.REFERENCE_ENTRY_PREFIX + '{}'}]
        self.assertTrue(reserved_comments.is_record_anchor(anchor))
        slot_child = row('north-merge-slot', issue_type='task', parent='m1')
        anchor_child = row('c9', issue_type='task', parent='m1')
        anchor_child['labels'] = ['reference']
        anchor_child['comments'] = [{'id': 'c-c9', 'text': reserved_comments.REFERENCE_ENTRY_PREFIX + '{}'}]
        rows = [row('m1', 'Target: 2026-12-30'), row('c1', issue_type='task', parent='m1'), anchor,
                row('south-merge-slot', 'Target: 2026-12-29'), slot_child, anchor_child]
        found = milestones(rows)
        self.assertEqual(['m1'], [item['id'] for item in found['items']])
        self.assertEqual((1, 1, 1), (found['total'], found['items'][0]['children_total'],
                                     found['items'][0]['children_open']))

    def test_the_block_carries_milestones(self):
        block = needed('glance_block')({'items': [], 'silent': [], 'stale': []}, {'flags': {}},
                                       milestones=milestones([row('m1', 'Target: 2026-12-30')]))
        self.assertEqual(['m1'], [item['id'] for item in block['milestones']['items']])


if __name__ == '__main__':
    unittest.main()
