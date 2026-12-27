"""kittrial-5bb.522 slice 5a: "Programs" in the rail and the /programs page (PLAN-k522s5.md sections 1 and 4.4).

Runs web/js/app.js under Node (tests/web_programs_rail_522s5.mjs, with tests/web_dom_shim.mjs) over a stubbed
transport that records every request. KITTRIAL_522S5_WEB names another web/js, for the base and for a mutant.

FF: fails first at 54b3f6e0, by assertion. GUARD: true before the slice, and kept true.
"""
import json
import os
import shutil
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import test_http_web  # noqa: E402

WEB = Path(os.environ.get('KITTRIAL_522S5_WEB') or ROOT / 'web' / 'js')
NONE = 'You can read no program project.'
FAILED = 'The project list could not be read just now.'
ROLES = ('viewer', 'contributor', 'coordinator', 'owner', 'superuser')
_RESULT = None


def observations(case):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = test_http_web.run_node_module(
            case, node, 'await import(process.argv[1])', (TESTS / 'web_programs_rail_522s5.mjs').as_uri(),
            (TESTS / 'web_dom_shim.mjs').as_uri(), (WEB / 'app.js').as_uri())
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    case.assertEqual({}, _RESULT.get('errors'), 'a section of the harness failed')
    return _RESULT


def at(data, *path):
    """The observation at `path`, or None: a missing one fails the assertion, it never raises."""
    for key in path:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def hrefs(found):
    return [card.get('href') for card in found or []]


class RailEntry(unittest.TestCase):

    def test_one_program_links_straight_to_its_page(self):  # FF, P2
        out = observations(self)
        self.assertEqual([{'href': '#/p/prog/program', 'count': None, 'current': None}],
                         at(out, 'one', 'home', 'rail', 'entries'))

    def test_several_programs_open_the_programs_list(self):  # FF, P3
        out = observations(self)
        self.assertEqual([{'href': '#/programs', 'count': '3', 'current': None}],
                         at(out, 'three', 'home', 'rail', 'entries'))
        self.assertEqual('Programs', at(out, 'three', 'list', 'page', 'title'))
        self.assertEqual([{'href': '#/p/prog/program', 'name': 'Prog', 'role': 'contributor'},
                          {'href': '#/p/second/program', 'name': 'Second', 'role': 'viewer'},
                          {'href': '#/p/third/program', 'name': 'Third', 'role': 'owner'}],
                         at(out, 'three', 'list', 'page', 'cards'))
        self.assertEqual('Program projects you can read. A program shows only the areas you may read.',
                         at(out, 'three', 'list', 'page', 'lede'))

    def test_no_program_no_entry(self):  # GUARD, P4
        out = observations(self)
        self.assertEqual([], at(out, 'none', 'home', 'rail', 'entries'))
        self.assertEqual(['My work', 'text:ProjectChoose a proj'], at(out, 'none', 'home', 'rail', 'sections'))

    def test_programs_entry_has_its_own_section_before_administration(self):  # FF, 1.3 placement
        out = observations(self)
        self.assertEqual(['My work', 'text:ProjectChoose a proj', 'Programs', 'People & access'],
                         at(out, 'threeSuperuser', 'home', 'rail', 'sections'))

    def test_archived_program_not_listed(self):  # FF, P1a
        out = observations(self)
        self.assertEqual('2', (at(out, 'archived', 'home', 'rail', 'entries') or [{}])[0].get('count'))
        self.assertEqual(['#/p/prog/program', '#/p/second/program'], hrefs(at(out, 'archived', 'list', 'page', 'cards')))

    def test_unusable_program_not_listed(self):  # FF, P1b
        out = observations(self)
        self.assertEqual('2', (at(out, 'unusable', 'home', 'rail', 'entries') or [{}])[0].get('count'))
        self.assertEqual(['#/p/prog/program', '#/p/second/program'], hrefs(at(out, 'unusable', 'list', 'page', 'cards')))

    def test_program_flag_is_strictly_true(self):  # FF, P1c
        out = observations(self)
        self.assertEqual('2', (at(out, 'loose', 'home', 'rail', 'entries') or [{}])[0].get('count'))
        self.assertEqual(['#/p/prog/program', '#/p/second/program'], hrefs(at(out, 'loose', 'list', 'page', 'cards')))

    def test_programs_entry_for_every_reading_role(self):  # FF, P6
        out = observations(self)
        entry = [{'href': '#/p/prog/program', 'count': None, 'current': None}]
        self.assertEqual({role: entry for role in ROLES}, out.get('roles'))

    def test_programs_entry_aria_current(self):  # FF, W12
        out = observations(self)
        self.assertEqual([['Programs', '#/programs']], at(out, 'three', 'list', 'rail', 'current'))
        self.assertEqual([['Program', '#/p/prog/program'], ['Programs', '#/p/prog/program']],
                         at(out, 'onProgram', 'rail', 'current'))

    def test_programs_entry_makes_no_request(self):  # GUARD, P5
        found = observations(self).get('homeCalls') or {}
        boot = found.get('without') or []
        self.assertEqual(['/v1/me/contributions', '/v1/me/work', '/v1/projects', '/v1/sessions/current'],
                         sorted(call.split(' ')[1].split('?')[0] for call in boot))
        self.assertEqual(sorted(boot), sorted(found.get('one') or []))
        self.assertEqual(sorted(boot), sorted(found.get('three') or []))


class ProgramsPage(unittest.TestCase):

    def test_programs_deep_link_with_none(self):  # FF, P4b
        out = observations(self)
        self.assertEqual('Programs', at(out, 'none', 'list', 'page', 'title'))
        self.assertEqual([NONE], at(out, 'none', 'list', 'page', 'empties'))
        self.assertEqual([], at(out, 'none', 'list', 'page', 'cards'))

    def test_programs_failed_read_is_an_error(self):  # FF, P4c and A17
        out = observations(self)
        during = at(out, 'failed', 'during', 'page') or {}
        self.assertIn(FAILED, ' '.join(during.get('alerts') or []))
        self.assertEqual(['Try again'], during.get('buttons'))
        self.assertNotIn(NONE, during.get('text') or '')
        self.assertEqual(['#/p/prog/program', '#/p/second/program'], hrefs(at(out, 'failed', 'after', 'page', 'cards')))
        # The rail, drawn before the page reads, shows the entry again too.
        self.assertEqual('2', (at(out, 'failed', 'after', 'rail', 'entries') or [{}])[0].get('count'))
        self.assertEqual({'GET /v1/projects'}, set(at(out, 'failed', 'retryCalls') or []))

    def test_late_retry_leaves_the_next_page_alone(self):  # FF, a form being typed in there is kept
        self.assertEqual({'had': True, 'same': True}, observations(self).get('lateRetry'))

    def test_programs_page_reads_the_list_again(self):  # FF, 1.3 "a deep link is fresh"
        out = observations(self)
        self.assertEqual(['#/p/prog/program', '#/p/second/program'], hrefs(at(out, 'fresh', 'page', 'cards')))

    def test_programs_page_logs_exactly_the_project_list(self):  # FF, C7
        found = observations(self).get('listCalls') or {}
        self.assertEqual('Programs', found.get('title'))
        self.assertEqual(['GET /v1/projects'], found.get('calls'))


class ClientAccessMatrix(unittest.TestCase):

    def test_access_matrix_client_requests(self):  # FF, A-c (the rail and /programs part)
        found = observations(self).get('matrix') or {}
        self.assertEqual(set(ROLES), set(found))
        for role in ROLES:
            with self.subTest(role=role):
                self.assertEqual(['#/p/prog/program', '#/p/second/program'], found[role].get('listed'))
                self.assertEqual(['GET /v1/projects'], found[role].get('list'))
                self.assertEqual(['GET /v1/projects/prog/program'], found[role].get('open'))
                self.assertEqual(sorted(found['viewer'].get('home')), sorted(found[role].get('home')))
                self.assertFalse([c for part in ('home', 'list', 'open') for c in found[role].get(part)
                                  if 'project=' in c])


if __name__ == '__main__':
    unittest.main()
