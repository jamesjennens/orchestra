"""kittrial-5bb.592 r4: `work --whole`, the queue in one read (the web service's whole-queue read).

Each `work` call is a new endpoint process that re-exports the project and recomputes the whole queue, so the web
service's walk of 100-row pages cost one process per page. --whole answers every row from --offset up to
WORK_WHOLE_MAX (1000, the service's QUEUE_MAX_PAGES x MAX_PAGE) in one call, with next_offset when more remain.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import http_service  # noqa: E402
import work  # noqa: E402


def open_rows(n):
    return [dict(id='trial-%04d' % i, title='Open task', issue_type='task', status='open', assignee=None,
                 description='', acceptance_criteria='', labels=[], comments=[]) for i in range(n)]


class WorkWholeTests(unittest.TestCase):
    def test_more_than_a_page_in_one_read(self):
        result = work.queue(open_rows(250), 'reader/read', ['--whole'])
        self.assertEqual((250, 250, None), (result['total'], len(result['items']), result['next_offset']))

    def test_the_bound_and_next_offset(self):
        result = work.queue(open_rows(work.WORK_WHOLE_MAX + 5), 'reader/read', ['--whole'])
        self.assertEqual((work.WORK_WHOLE_MAX, work.WORK_WHOLE_MAX), (len(result['items']), result['next_offset']))
        rest = work.queue(open_rows(work.WORK_WHOLE_MAX + 5), 'reader/read', ['--whole', '--offset', str(work.WORK_WHOLE_MAX)])
        self.assertEqual((5, None), (len(rest['items']), rest['next_offset']))

    def test_the_same_rows_as_the_pages_in_the_same_order(self):
        rows = open_rows(230)
        whole = [r['task'] for r in work.queue(rows, 'reader/read', ['--whole'])['items']]
        paged = []
        for offset in (0, 100, 200):
            paged += [r['task'] for r in work.queue(rows, 'reader/read', ['--limit', '100', '--offset', str(offset)])['items']]
        self.assertEqual(paged, whole)

    def test_whole_with_limit_is_refused(self):
        # codexrev S1: an abbreviation argparse accepts ('--lim') is refused too: the exclusion is argparse's own.
        for args in (['--whole', '--limit', '50'], ['--limit=50', '--whole'], ['--whole', '--lim', '1'], ['--li=5', '--whole']):
            with self.subTest(args=args), self.assertRaises(ValueError) as refused:
                work.queue(open_rows(3), 'reader/read', args)
            self.assertIn('--whole', str(refused.exception))

    def test_a_plain_page_is_unchanged(self):
        result = work.queue(open_rows(250), 'reader/read', [])
        self.assertEqual((250, 20, 20), (result['total'], len(result['items']), result['next_offset']))

    def test_the_bound_is_the_services(self):
        self.assertEqual(http_service.EndpointBackend.QUEUE_MAX_PAGES * http_service.MAX_PAGE, work.WORK_WHOLE_MAX)

    def test_help_names_it(self):
        payload = work.help_payload('work')
        self.assertIn('--whole', payload['usage'])
        self.assertIn('--whole', [o['flag'] for o in payload['options']])
        self.assertIn('whole', payload['limits'])



class ContradictoryMetadata(unittest.TestCase):
    """codexrev S2: a page whose own fields disagree is incomplete, never complete. An empty page at offset 0 that
    declares a total above what it carries, with no next_offset, used to read as complete."""

    def whole(self, page):
        backend = object.__new__(http_service.EndpointBackend)
        backend.actor_namespace = 'reader'
        backend._run = lambda *args, **kwargs: page
        return backend._whole_queue('alpha')[1]

    def test_a_declared_total_above_the_rows_is_incomplete(self):
        self.assertFalse(self.whole({'items': [], 'total': 1500, 'next_offset': None}))
        self.assertFalse(self.whole({'items': [{'task': 'a'}] * 3, 'total': 5, 'next_offset': None}))

    def test_consistent_pages_keep_their_answer(self):
        self.assertTrue(self.whole({'items': [{'task': 'a'}] * 3, 'total': 3, 'next_offset': None}))
        self.assertTrue(self.whole({'items': [], 'total': 0, 'next_offset': None}))
        self.assertFalse(self.whole({'items': [{'task': 'a'}] * 3, 'total': 9, 'next_offset': 3}))

if __name__ == '__main__':
    unittest.main()
