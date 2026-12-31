"""kittrial-5bb.592 r8: codexrev's delta REQUEST CHANGES on r7 (2026-12-05 04:34Z), the pure parts.

id-length-and-kept (MUST, codexrev 5; Neon NOTE-1; PM ruling (b)): an issue id is bounded as the kit documents it
  (lane_state.TASK_ID: 1 + 160 characters, 161 in all). A valid-shaped id just beyond the bound is refused, in a row
  and as a kept id, before any dolt process.
guard-and-shapes (MUST, codexrev 3 and 4):
- the closed-comment guard covers which issue a comment is on, so a comment moved between two closed issues moves it;
- the whole result is checked before a page is complete or an index replaced: each row's required fields, each
  aggregate's type (labels, dependencies, comments: an array or null, never a string or a boolean), each comment and
  dependency an object, and the batch clock a database time. The legitimate null and empty aggregates stay accepted.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402

ROW = {'id': 'alpha-1', 'title': 't', 'status': 'open', 'priority': 2, 'issue_type': 'task',
       'created_at': '2026-12-04 10:00:00.000000', 'updated_at': '2026-12-04 10:00:00.000000',
       '_labels': None, '_deps': None, '_comments': None, '_blocking_dependents': 0}   # r9: the projected keys are present


def answer(**over):
    return {'alpha/rows': [dict(ROW, **over)]}


class IdLength(unittest.TestCase):
    def test_the_documented_bound_holds_for_a_valid_shaped_id(self):
        self.assertEqual(161, direct.ISSUE_ID_MAX)
        at = 'pp-' + 'a' * (direct.ISSUE_ID_MAX - 3)
        beyond = at + 'a'
        self.assertEqual(161, len(at))
        self.assertEqual([at], [r['id'] for r in direct.export_rows(answer(id=at), 'alpha')])
        self.assertIn("'%s'" % at, direct.build_batch([('alpha', 'alpha')], {
            'alpha': {'t': '2026-12-04 10:00:00', 'closed_open': [at]}}))
        calls = []
        with mock.patch('subprocess.run', side_effect=lambda *a, **k: calls.append(a)):
            with self.assertRaises(ValueError):
                direct.export_rows(answer(id=beyond), 'alpha')
            with self.assertRaises(ValueError):
                direct.build_batch([('alpha', 'alpha')], {'alpha': {'t': '2026-12-04 10:00:00', 'closed_open': [beyond]}})
            with self.assertRaises(ValueError):
                direct._project_queries('alpha', 'alpha', {'t': '2026-12-04 10:00:00', 'closed_open': [beyond]})
        self.assertEqual([], calls)


class Shapes(unittest.TestCase):
    def test_the_legitimate_null_and_empty_aggregates_are_accepted(self):
        for over in ({}, {'_labels': None, '_deps': None, '_comments': None}, {'_labels': [], '_deps': [], '_comments': []},
                     {'_labels': ['x'], '_comments': [{'id': 'c-1', 'issue_id': 'alpha-1', 'author': 'a', 'text': 't',
                                                       'created_at': '2026-12-04 10:00:00.000000'}]}):
            with self.subTest(over=over):
                self.assertEqual(['alpha-1'], [r['id'] for r in direct.export_rows(answer(**over), 'alpha')])

    def test_a_malformed_aggregate_is_refused(self):
        # codexrev 4: a string labels aggregate, a boolean comments aggregate: 200, complete:true, the index replaced.
        for over in ({'_labels': 'x'}, {'_labels': True}, {'_labels': [7]}, {'_comments': True}, {'_comments': 'x'},
                     {'_comments': [7]}, {'_comments': [None]}, {'_deps': False}, {'_deps': 'x'}, {'_deps': [3]},
                     {'_blocking_dependents': 'x'}):
            with self.subTest(over=over), self.assertRaises(ValueError):
                direct.export_rows(answer(**over), 'alpha')

    def test_a_row_without_its_required_fields_is_refused(self):
        # codexrev 4: an issue with only its id was read as a task.
        with self.assertRaises(ValueError):
            direct.export_rows({'alpha/rows': [{'id': 'alpha-1'}]}, 'alpha')
        for field in ('title', 'status', 'priority', 'issue_type', 'created_at', 'updated_at'):
            with self.subTest(missing=field), self.assertRaises(ValueError):
                row = dict(ROW); row.pop(field)
                direct.export_rows({'alpha/rows': [row]}, 'alpha')
        for field, value in (('status', 7), ('priority', 'high'), ('priority', True), ('issue_type', None),
                             ('updated_at', None), ('updated_at', 5)):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                direct.export_rows(answer(**{field: value}), 'alpha')

    def test_the_batch_clock_must_be_a_database_time(self):
        self.assertEqual('2026-12-04 10:00:00.123456', direct.batch_clock({'_/clock': [{'t': '2026-12-04 10:00:00.123456'}]}))
        for bad in ({}, {'_/clock': []}, {'_/clock': [{}]}, {'_/clock': [{'t': None}]}, {'_/clock': [{'t': 'soon'}]},
                    {'_/clock': [{'t': '2026-13-04 10:00:00'}]}, {'_/clock': [{'t': 7}]}, {'_/clock': 'x'}):
            with self.subTest(answer=bad), self.assertRaises(ValueError):
                direct.batch_clock(bad)


class TheGuard(unittest.TestCase):
    def test_the_comment_guard_covers_which_issue_a_comment_is_on(self):
        # codexrev 3: a comment moved between two closed issues left the guard unchanged.
        sql = direct._guard_query('alpha', 'alpha')
        self.assertIn('CONCAT(c.`issue_id`, CHAR(0), c.`id`', sql)
        self.assertEqual(4, direct.INDEX_SCHEMA)          # kittrial-c3rh: `until` and `one_read`


if __name__ == '__main__':
    unittest.main()
