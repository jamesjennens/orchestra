"""kittrial-5bb.650.5 (PLAN-6505 sections 4.1 and 9.2): the glance view of the program read, over HTTP.

GET /v1/projects/{program}/program?view=glance keeps the program read's one route, its one gate and its per-area
checks. This module holds the argument rules (slice S0) and the authorization tests A1-A11 (slice S1 on).
"""
import json
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import program_view
import test_bd_label_aliases as fixture
import trace_read
from test_program_links import LinkCase


def needed(name):
    """A program_view function this slice adds: a missing one is a failure, not an error."""
    found = getattr(program_view, name, None)
    if found is None:
        raise AssertionError('program_view.%s is not there' % name)
    return found


class ViewArgumentTests(unittest.TestCase):
    """S0: --view is taken once, as full or glance, and the full view's own arguments are unchanged."""

    def test_the_view_argument_is_full_or_glance_once(self):
        needed('split_view')
        self.assertEqual((['--limit', '5'], 'full'), program_view.split_view(['--limit', '5']))
        self.assertEqual((['--limit', '5'], 'glance'), program_view.split_view(['--view', 'glance', '--limit', '5']))
        self.assertEqual(([], 'full'), program_view.split_view(['--view', 'full']))
        for bad in (['--view', 'x'], ['--view'], ['--view', 'glance', '--view', 'full'], ['--view', 'GLANCE']):
            with self.assertRaises(ValueError, msg=bad):
                program_view.split_view(bad)

    def test_the_glance_view_refuses_a_page_of_a_section_it_does_not_read(self):
        needed('check_view')
        for name in ('--requirements-offset', '--decisions-offset', '--suggestions-offset', '--interfaces-offset'):
            options = program_view.parse_args([name, '50'])
            with self.assertRaises(ValueError, msg=name):
                program_view.check_view('glance', options)
            program_view.check_view('full', options)
        program_view.check_view('glance', program_view.parse_args(['--offset', '50', '--limit', '10']))

    @unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_the_endpoint_refuses_a_bad_view_before_anything_is_read(self):
        for args in (['--view', 'x'], ['--view', 'glance', '--decisions-offset', '1']):
            with self.assertRaises(ValueError, msg=args):
                fixture.endpoint.program_answer(Path('/nonexistent-root'), Path('/nonexistent-root/projects/pp'),
                                                'pp', args, 'op', key_projects=frozenset({'pp'}), by_service=False)
        # the readable-set refusal still comes first, with --view too (A9's rule)
        with self.assertRaises(ValueError) as refused:
            fixture.endpoint.program_answer(Path('/nonexistent-root'), Path('/nonexistent-root/projects/pp'), 'pp',
                                            ['--view', 'glance', '--readable', 'qq'], 'op',
                                            key_projects=frozenset({'pp'}), by_service=False)
        self.assertEqual(trace_read.READABLE_REFUSED, str(refused.exception))


class ViewRouteTests(LinkCase):
    """S0 over HTTP: the route takes view=full|glance and refuses anything else; view=full is today's answer."""

    def setUp(self):
        super().setUp()
        for area in ('north', 'south'):
            self.admit(area)
            self.join(area)

    def get(self, query, who='vera'):
        return self.request('GET', '/v1/projects/prog/program' + query, token=self.tokens[who])

    def test_a_view_other_than_full_or_glance_is_refused(self):
        # A blank value is no value: the query parser drops it, as for every other argument of the route.
        for query in ('?view=x', '?view=GLANCE', '?view=glance&decisions_offset=1',
                      '?view=glance&interfaces_offset=2'):
            answer = self.get(query)
            self.assertIn(answer.status, (400, 422), (query, answer.data))
        self.assertEqual(200, self.get('?view=glance&decisions_offset=0').status)

    def test_view_full_is_the_answer_without_a_view(self):
        def stable(data):
            data = json.loads(json.dumps(data))
            data.pop('generated_at', None)
            return data
        self.assertEqual(stable(self.get('').data), stable(self.get('?view=full').data))

    def test_a_non_reader_gets_the_same_404_with_a_view(self):
        missing = self.request('GET', '/v1/projects/nosuch/program?view=glance', token=self.tokens['otto'])
        for query in ('?view=glance', '?view=x', ''):
            answer = self.get(query, who='otto')
            self.assertEqual((404, missing.data['error']), (answer.status, answer.data['error']), query)


if __name__ == '__main__':
    unittest.main()
