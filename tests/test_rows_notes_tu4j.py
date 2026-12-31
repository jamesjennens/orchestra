"""The reader's notes on the rows work (kittrial-tu4j): A-KS34-01, -02 and -04.

-01: the open dependencies of a row are named in one order, whatever order the rows hold them in.
-02: the Overview batch reads a task named twice once.
-04: a database time the export would refuse is refused by the direct read too.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402
import http_service as web  # noqa: E402
import work  # noqa: E402


def blocks(*ids):
    return [dict(type='blocks', depends_on_id=i) for i in ids]


class OpenDependencyOrder(unittest.TestCase):
    def test_the_ids_are_sorted_whatever_the_row_order(self):
        others = [dict(id=i, status='open') for i in ('pp-nvi', 'pp-1qb', 'pp-hgb', 'pp-euz', 'pp-54q', 'pp-7qq')]
        others.append(dict(id='pp-done', status='closed'))
        ids = ['pp-nvi', 'pp-1qb', 'pp-hgb', 'pp-done', 'pp-euz', 'pp-54q', 'pp-7qq']
        expected = ['pp-1qb', 'pp-54q', 'pp-7qq', 'pp-euz', 'pp-hgb', 'pp-nvi']
        for order in (ids, list(reversed(ids))):
            with self.subTest(order=order):
                row = dict(id='pp-a', dependencies=blocks(*order))
                self.assertEqual(expected, work.open_dependency_ids(row, others))
                # The claim refusal names the first five of the same order, and how many more.
                self.assertEqual('Task is blocked by an open dependency: `pp-1qb`, `pp-54q`, `pp-7qq`, `pp-euz`, '
                                 '`pp-hgb` (and 1 more). Close it first.',
                                 work.open_dependency_sentence(work.open_dependency_ids(row, others)))

    def test_the_other_side_status_on_the_edge_sorts_the_same(self):
        edges = [dict(type='blocks', depends_on_id=i, depends_on_status='open') for i in ('pp-b', 'pp-a', 'pp-c')]
        self.assertEqual(['pp-a', 'pp-b', 'pp-c'], work.open_dependency_ids(dict(dependencies=edges), []))


class OverviewDuplicates(unittest.TestCase):
    def backend(self, **run):
        backend = object.__new__(web.EndpointBackend)
        backend.actor_namespace = 'web'
        backend._run = Mock(**run)
        return backend

    def test_a_task_named_twice_is_read_once_on_a_legacy_endpoint(self):
        backend = self.backend(return_value={'review': {}})
        details = backend.task_details('pp', ['pp-a', 'pp-b', 'pp-b', 'pp-a'])
        self.assertEqual(['pp-a', 'pp-b'], list(details))
        self.assertEqual([['pp-a'], ['pp-b']], [c.args[3][:1] for c in backend._run.call_args_list])

    def test_a_task_named_twice_is_sent_once_to_a_new_endpoint(self):
        backend = self.backend(return_value={'overview_briefs': {'pp-a': '{}', 'pp-b': '{}'}})
        self.assertEqual(['pp-a', 'pp-b'], list(backend.task_details('pp', ['pp-a', 'pp-b', 'pp-a'])))
        backend._run.assert_called_once()
        self.assertEqual(['pp-a', 'pp-b'], backend._run.call_args.kwargs['extra']['overview_tasks'])

    def test_a_legacy_refusal_of_the_first_still_reads_each_other_task_once(self):
        backend = self.backend(side_effect=[web.not_found('Task not found'), {'review': {}}])
        self.assertEqual(['pp-b'], list(backend.task_details('pp', ['pp-gone', 'pp-b', 'pp-b'])))
        self.assertEqual(2, backend._run.call_count)


class DatabaseTimes(unittest.TestCase):
    def test_a_whole_second_from_year_1000_on_is_written_as_the_export_writes_it(self):
        for value, expected in (('2026-12-04 10:00:00', '2026-12-04T10:00:00Z'),
                                ('2026-12-04 10:00:00.000000', '2026-12-04T10:00:00Z'),
                                ('2026-12-04 10:00:00.0', '2026-12-04T10:00:00Z'),
                                ('1000-01-01 00:00:00', '1000-01-01T00:00:00Z'),
                                ('9999-12-31 23:59:59', '9999-12-31T23:59:59Z')):
            with self.subTest(value=value):
                self.assertEqual(expected, direct._when(value))

    def test_no_time_stays_none(self):
        self.assertIsNone(direct._when(None))

    def test_an_early_year_a_fraction_or_another_shape_is_refused(self):
        for value in ('0001-01-01 00:00:00', '0001-01-01 00:00:00.000000', '0999-12-31 23:59:59',
                      '2026-12-04 10:00:00.5', '2026-12-04 10:00:00.000001', '2026-12-04 10:00:00.',
                      '2026-12-04T10:00:00Z', '2026-12-04 10:00', '2026-13-04 10:00:00', '2026-12-04 24:00:00',
                      '', '2026-12-04 10:00:00 ', '２０２６-12-04 10:00:00', 20261204, b'2026-12-04 10:00:00'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                direct._when(value)

    def test_a_refused_time_makes_the_rows_unusable(self):
        base = {'id': 'alpha-1', 'title': 't', 'status': 'open', 'priority': 0, 'issue_type': 'task',
                'created_at': '0001-01-01 00:00:00.000000', 'updated_at': '2026-12-04 10:00:00.000000',
                '_labels': None, '_deps': None, '_comments': None, '_blocking_dependents': 0}
        with self.assertRaises(ValueError):
            direct.export_rows({'alpha/rows': [base]}, 'alpha')


if __name__ == '__main__':
    unittest.main()
