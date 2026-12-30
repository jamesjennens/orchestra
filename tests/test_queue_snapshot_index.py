"""The full work queue shares one activity index over its final rows."""
import copy
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing
import work
from test_briefing import comment, rows, save_cp

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def task(i, closed=False):
    return dict(id='pp-t%d' % i, title='Task %d' % i, issue_type='task',
                assignee='alice/session' if i % 2 else None,
                status='closed' if closed else 'open', labels=[], dependencies=[],
                comments=[comment(i, 'Sample %d' % i, author='bob/session')])


def event(*parents):
    return dict(id='pp-event', issue_type='event', status='closed', title='Change',
                created_at='2026-09-15T10:00:00Z', created_by='bob/session',
                dependencies=[dict(type='parent-child', depends_on_id=p) for p in parents],
                comments=[comment('note', 'Event note')])


class CountingRows(list):
    visits = 0

    def __iter__(self):
        for item in super().__iter__():
            self.visits += 1
            yield item


class QueueIndexTests(unittest.TestCase):
    def compare(self, data):
        for caller in (None, 'coordinator'):
            with self.subTest(caller=caller):
                def wire():
                    page = work.queue(copy.deepcopy(data), 'reader', ['--whole'],
                                      comment_caller=caller, now=NOW)
                    return json.dumps(page, ensure_ascii=False, indent=2).encode('utf-8')

                with patch.object(briefing, 'snapshot_index', return_value=None):
                    before = wire()
                with patch.object(briefing, 'snapshot_index', wraps=briefing.snapshot_index) as build:
                    after = wire()
                build.assert_called_once()
                self.assertEqual(before, after)

    def test_duplicate_ids_keep_the_ambiguous_task(self):
        self.compare([task(1), dict(task(1), title='Duplicate'), task(2)])

    def test_malformed_rows_and_unreadable_checkpoint(self):
        self.compare([dict(id='pp-bad', malformed=True, error='Damaged row'),
                      dict(malformed=True), task(1),
                      dict(task(2), comments=[comment(8, briefing.PREFIX+'{')])])

    def test_record_anchors_and_reserved_comments_are_hidden(self):
        hidden = comment('record', 'Kind: reference-entry-v1\n{}')
        anchor = dict(task(3), labels=['reference'], comments=[hidden])
        child = dict(event('pp-t1'), labels=['reference'], comments=[hidden, comment(7)])
        self.compare([dict(task(1), comments=[hidden, comment(5)]), task(2), anchor, child])

    def test_event_with_two_parents_and_a_repeated_edge(self):
        self.compare([task(1), task(2), event('pp-t1', 'pp-t2', 'pp-t1')])

    def test_an_event_without_an_id_hides_no_other_task(self):
        """The one difference to the scan per task: that left the fields of every task empty."""
        damaged = event('pp-t1')
        del damaged['id']
        for caller, coverage in ((None, None), ('coordinator', 'snapshot')):
            with self.subTest(caller=caller):
                page = work.queue([task(1), task(2), damaged], 'reader', ['--whole'], comment_caller=caller, now=NOW)
                self.assertEqual([item['task'] for item in page['items']], ['pp-t1', 'pp-t2'])
                self.assertTrue(all(item['wait_newer_activity_marker'].startswith('pp-t') for item in page['items']))
                self.assertEqual({item['newer_activity_coverage'] for item in page['items']}, {coverage})

    def test_checkpoint_and_later_comment(self):
        data = rows()
        save_cp(data, 'cp1')
        data[0]['comments'].append(comment('late', 'Please revise', author='reviewer'))
        self.compare(data)

    def test_one_index_and_no_project_walk_per_task(self):
        original = briefing.snapshot
        for closed in (32, 64):
            for caller in (None, 'coordinator'):
                with self.subTest(closed=closed, caller=caller):
                    data = CountingRows([task(i) for i in range(6)] +
                                        [task(10+i, True) for i in range(closed)])
                    calls = []

                    def counted(items, project, tid, **kwargs):
                        self.assertIs(items, data)
                        start = data.visits
                        result = original(items, project, tid, **kwargs)
                        calls.append((tid, data.visits-start, kwargs.get('index')))
                        return result

                    with patch.object(briefing, 'snapshot_index', wraps=briefing.snapshot_index) as build, \
                            patch.object(briefing, 'snapshot', side_effect=counted):
                        work.queue(data, 'reader', ['--whole'], comment_caller=caller, now=NOW)
                    build.assert_called_once()
                    self.assertIs(build.call_args.args[0], data)
                    self.assertCountEqual([tid for tid, _, _ in calls], ['pp-t%d' % i for i in range(6)])
                    self.assertTrue(all(n == 0 for _, n, _ in calls))
                    self.assertIsNotNone(calls[0][2])
                    self.assertTrue(all(index is calls[0][2] for _, _, index in calls))


if __name__ == '__main__':
    unittest.main()
