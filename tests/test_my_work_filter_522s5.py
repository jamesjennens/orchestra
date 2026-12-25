"""kittrial-5bb.522 slice 5b: My work's optional project filter (docs/design/PROJECT_CROSS_SECTION_DESIGN.md §2, §6,
§7 slice 5, §8 Q3).

Runs web/js/app.js under Node (tests/web_my_work_filter_522s5.mjs, with tests/web_dom_shim.mjs) against a stub
transport that records every request. The rules:
- With no filter My work is byte-identical to 54b3f6e0 except for one added div[data-work-filter], whose contents are
  fixed: the golden, tests/fixtures/my_work_unfiltered_54b3f6e0.json, was captured by this harness from web/js at
  54b3f6e0 and is never captured again (its sha256 is below). It holds an owner's and a viewer's page, complete and
  incomplete.
- A filter narrows the three task tables only, is named on the page, sends no request, lives in ?project=, and is
  never a permission. A project My work did not read is named with its reason and never shown as empty.

[guard] marks a test that passes at 54b3f6e0 by design; every other test here fails there, by assertion.
KITTRIAL_522S5_WEB=<web/js> runs the same observations over another copy (the mutants, and the base).
"""
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import test_http_web  # noqa: E402

WEB = Path(os.environ.get('KITTRIAL_522S5_WEB') or ROOT / 'web' / 'js')
GOLDEN = TESTS / 'fixtures' / 'my_work_unfiltered_54b3f6e0.json'
GOLDEN_SHA256 = 'dd75d142e6d660d4ff04e38d31c7f96ee617921e9008fb34edb8fc4cc1e7f3ab'
CSS = WEB.parent / 'css' / 'app.css'
BASE = '54b3f6e0bc5129e3d611b0f7d954ac61cdea42e9'
VARIANTS = ('owner/complete', 'owner/incomplete', 'viewer/complete', 'viewer/incomplete')
ROLES = ('viewer', 'contributor', 'coordinator', 'owner', 'superuser')
OTHERS = 'other panels: all projects · change · show all projects'
ALPHA_ROWS = {'Revisions requested': {'count': '1 in Alpha', 'rows': ['a4']},
              'Waiting for your review': {'count': '2 in Alpha', 'rows': ['a2', 'a3']},
              'Assigned to you': {'count': '2 in Alpha', 'rows': ['a1', 'a5']}}
BETA_ROWS = {'Revisions requested': {'count': '2 in Beta', 'rows': ['b3', 'b4']},
             'Waiting for your review': {'count': '1 in Beta', 'rows': ['b2']},
             'Assigned to you': {'count': '1 in Beta', 'rows': ['b1']}}
READ = [['all', 'All projects'], ['alpha', 'Alpha'], ['beta', 'Beta'], ['gamma', 'Gamma'], ['delta', 'Delta']]


def web_uri():
    return WEB.resolve().as_uri().rstrip('/') + '/'


@functools.lru_cache(maxsize=None)
def _run(node):
    return test_http_web.run_node_module(
        unittest.TestCase(), node, 'await import(process.argv[1])', (TESTS / 'web_my_work_filter_522s5.mjs').as_uri(),
        (TESTS / 'web_dom_shim.mjs').as_uri(), web_uri(), 'all')


def observations(case):
    node = shutil.which('node')
    if not node:
        case.skipTest('node is not installed')
    done = _run(node)
    case.assertEqual(0, done.returncode, done.stderr[-3000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


def golden():
    return json.loads(GOLDEN.read_text(encoding='utf-8'))


def first_difference(want, got):
    at = next((i for i, (a, b) in enumerate(zip(want, got)) if a != b), min(len(want), len(got)))
    return 'first difference at %d: %r against %r' % (at, want[max(0, at - 80):at + 80], got[max(0, at - 80):at + 80])


class Case(unittest.TestCase):
    maxDiff = None

    def seen(self, name):
        out = observations(self)
        self.assertNotIn(name, out.get('errors') or {}, (out.get('errors') or {}).get(name))
        return out.get(name) or {}

    def assertSameBytes(self, want, got, label):
        self.assertIsNotNone(got, label)
        if want.encode('utf-8') != got.encode('utf-8'):
            self.fail('%s: %s' % (label, first_difference(want, got)))

    @staticmethod
    def options(look):
        return [option[:2] for option in (look.get('select') or {}).get('options') or []]

    @staticmethod
    def labels(look):
        return [b['text'] for b in look.get('buttons') or []]

    def button(self, look, label):
        found = [b for b in look.get('buttons') or [] if b['text'] == label]
        self.assertEqual(1, len(found), 'no one button %r in %r' % (label, self.labels(look)))
        return found[0]

    def assertFiltered(self, look, name, value):
        """The positive condition: the page is filtered to `name`, by its address and by its select."""
        self.assertEqual(['Showing: tasks in %s · %s' % (name, OTHERS)], look.get('showing'))
        self.assertEqual('#/?project=' + value, look.get('hash'))
        self.assertEqual(value.replace('%3A', ':'), (look.get('select') or {}).get('value'))
        self.assertFalse(look['select']['hidden'])


class UnfilteredPage(Case):
    def test_golden_is_the_base_capture(self):
        """[guard] The golden is the one captured at 54b3f6e0; a later capture fails here."""
        self.assertEqual(GOLDEN_SHA256, hashlib.sha256(GOLDEN.read_bytes()).hexdigest())
        self.assertEqual(BASE, golden()['base'])
        self.assertEqual(sorted(VARIANTS), sorted(golden()['variants']))
        # It holds what it must compare: a key and its count when complete, none (and the banner) when not.
        self.assertEqual(['11'], golden()['variants']['owner/complete']['counts']['keyNum'])
        self.assertEqual([], golden()['variants']['owner/incomplete']['counts']['keyNum'])

    def test_unfiltered_my_work_equals_base_byte_for_byte(self):
        """[guard] C8: an owner's and a viewer's page, a remembered project stored, minus the one filter div."""
        seen = self.seen('unfiltered')
        for variant in VARIANTS:
            want, got = golden()['variants'][variant], seen.get(variant) or {}
            self.assertEqual(want['counts'], got.get('counts'), variant)
            self.assertSameBytes(want['main'], got.get('main'), variant)

    def test_all_and_empty_mean_no_filter(self):
        """[guard] #/?project=all and #/?project= are the same page."""
        seen = self.seen('noFilterSpellings')
        self.assertEqual(4, len(seen))
        for name, got in seen.items():
            want = golden()['variants'][name.split()[0] + '/complete']
            self.assertEqual(want['counts'], got['counts'], name)
            self.assertSameBytes(want['main'], got['main'], name)
            self.assertEqual(want['requests'], got['requests'], name)

    def test_blank_project_means_no_filter(self):
        """F7: ?project= is trimmed, and a blank one is the unfiltered page."""
        seen = self.seen('blanks')
        want = golden()['variants']['owner/complete']
        self.assertEqual(3, len(seen.get('blank') or {}))
        for query, got in seen['blank'].items():
            self.assertSameBytes(want['main'], got['main'], query)
            self.assertEqual(want['requests'], got['requests'], query)
        self.assertEqual(BETA_ROWS, seen['padded']['tables'])
        self.assertEqual(['Showing: tasks in Beta · ' + OTHERS], seen['padded']['showing'])

    def test_unfiltered_requests_equal_base(self):
        """[guard] The load makes the base's requests, queries included."""
        seen = self.seen('unfiltered')
        for variant in VARIANTS:
            want = golden()['variants'][variant]['requests']
            self.assertEqual(['GET /v1/me/contributions?limit=50', 'GET /v1/me/work', 'GET /v1/projects',
                              'GET /v1/sessions/current'], want)
            self.assertEqual(want, (seen.get(variant) or {}).get('requests'), variant)

    def test_render_is_independent_of_tz_and_locale(self):
        """[guard] Two processes in two time zones and locales serialize the same pages."""
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        pages = []
        for extra in ({'TZ': 'UTC', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8'},
                      {'TZ': 'Pacific/Chatham', 'LANG': 'de_DE.UTF-8', 'LC_ALL': 'de_DE.UTF-8'}):
            done = subprocess.run(
                [node, str(TESTS / 'web_my_work_filter_522s5.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(), web_uri(), 'unfiltered'],
                capture_output=True, text=True, encoding='utf-8', env={**os.environ, **extra},
                timeout=test_http_web.NODE_SUBPROCESS_TIMEOUT_SECONDS)
            self.assertEqual(0, done.returncode, done.stderr[-3000:])
            pages.append(json.loads(done.stdout.strip().splitlines()[-1])['unfiltered'])
        self.assertEqual(sorted(VARIANTS), sorted(pages[0]))
        for variant in VARIANTS:
            self.assertSameBytes(pages[0][variant]['main'], pages[1][variant]['main'], variant)

    def test_unfiltered_filter_div_is_fixed(self):
        """One added div, right after the page head, whose contents are exactly these."""
        walk = self.seen('walk')
        start = walk.get('start') or {}
        self.assertEqual(1, start.get('filterDivs'))
        self.assertEqual(['HEAD', 'FILTER', 'Waiting on you'], start['order'][:3])
        link = {'type': 'button'}
        want = ['DIV', {'data-work-filter': ''}, {'className': 'stack'}, [], [
            ['DIV', {}, {'className': 'filters'}, [], [
                ['BUTTON', {'aria-pressed': 'false', 'data-action': 'only-project', **link}, {}, ['click'], ['Only Alpha']],
                ['BUTTON', {'aria-controls': 'work-project-filter', 'aria-expanded': 'false', 'data-action': 'choose-project', **link},
                 {'className': 'link'}, ['click'], ['Other project…']],
                ['SELECT', {'aria-label': 'Filter by project', 'data-work-filter': 'project', 'id': 'work-project-filter'},
                 {'hidden': True, 'value': 'all'}, ['change'],
                 [['OPTION', {}, {'value': value, **({'selected': True} if value == 'all' else {})}, [], [text]] for value, text in READ]]]]]]
        self.assertEqual(want, walk.get('startDiv'))


class TheChip(Case):
    def test_chip_sets_project_query_by_replace_state(self):
        walk = self.seen('walk')
        self.assertTrue(walk.get('pressedAlpha'), 'no chip "Only Alpha"')
        self.assertFiltered(walk['alpha'], 'Alpha', 'alpha')
        self.assertEqual(['#/?project=alpha'], walk['alpha']['replaces'])
        self.assertEqual([], walk['alpha']['pushes'])
        self.assertEqual('true', self.button(walk['alpha'], 'Only Alpha')['pressed'])
        self.assertFiltered(walk['beta'], 'Beta', 'beta')
        self.assertEqual([], walk['beta']['pushes'])

    def test_chip_default_follows_last_opened_project(self):
        seen = self.seen('lastOpened')
        self.assertEqual(['Only Alpha', 'Other project…'], self.labels(seen.get('before') or {}))
        self.assertEqual(['Only Beta', 'Other project…'], self.labels(seen['after']))
        # it only labels the chip: the page is not filtered by it (Q3)
        self.assertEqual([], seen['after']['showing'])

    def test_pressed_chip_clears_the_filter(self):
        walk = self.seen('walk')
        self.assertTrue(walk.get('pressedAgain'))
        self.assertEqual('#/', walk['unpressed']['hash'])
        self.assertSameBytes(walk['startWhole'], walk['unpressedWhole'], 'the chip pressed twice')
        self.assertTrue(walk['choseAll'])
        self.assertEqual('#/', walk['selectAll']['hash'])
        self.assertSameBytes(walk['startWhole'], walk['selectAllWhole'], 'All projects chosen in the select')

    def test_filter_disclosure_aria(self):
        """C3: aria-expanded and aria-controls, and what they say is so."""
        seen = self.seen('disclosure')
        for name, label in (('other', 'Other project…'), ('filterBy', 'Filter by project…')):
            got = seen.get(name) or {}
            self.assertTrue(got.get('pressed'), label)
            for state, expanded in (('before', 'false'), ('open', 'true'), ('shut', 'false')):
                b = self.button(got[state], label)
                self.assertEqual(expanded, b['expanded'], (label, state))
                self.assertEqual(got[state]['select']['id'], b['controls'], (label, state))
                self.assertEqual(expanded == 'false', got[state]['select']['hidden'], (label, state))
            self.assertEqual('#/', got['open']['hash'])
            self.assertTrue(got['chose'])
            self.assertFiltered(got['chosen'], 'Beta', 'beta')
        self.assertEqual(['Filter by project…'], self.labels(seen['filterBy']['before']))

    def test_focus_kept_after_redraw(self):
        walk, more = self.seen('walk'), self.seen('disclosure')
        self.assertTrue(walk.get('pressedAlpha'), 'no chip "Only Alpha"')
        self.assertEqual('BUTTON Only Alpha', walk['alpha']['focus'])
        self.assertEqual('SELECT', walk['afterChange']['focus'])
        self.assertEqual('SELECT', walk['beta']['focus'])
        self.assertEqual('BUTTON Only Alpha', walk['all']['focus'])
        self.assertEqual('BUTTON Only Alpha', walk['unpressed']['focus'])
        self.assertEqual('BUTTON Only Alpha', walk['selectAll']['focus'])
        self.assertEqual('BUTTON Other project…', more['other']['open']['focus'])
        self.assertEqual('SELECT', more['other']['chosen']['focus'])
        self.assertEqual('BUTTON Filter by project…', more['filterBy']['cleared']['focus'])

    def test_late_click_writes_nothing(self):
        """The chip of a page already left puts no filter on the next page's address."""
        seen = self.seen('lateClick')
        self.assertTrue(seen.get('had'), 'no chip "Only Alpha"')
        self.assertEqual(('#/projects', []), (seen['hash'], seen['replaces']))


class TheFilteredPage(Case):
    def test_filter_is_named_showing_and_counts(self):
        walk = self.seen('walk')
        alpha, beta = walk.get('alpha') or {}, walk.get('beta') or {}
        self.assertFiltered(alpha, 'Alpha', 'alpha')
        self.assertTrue(alpha['showingIsLast'])
        self.assertEqual(ALPHA_ROWS, alpha['tables'])
        self.assertFiltered(beta, 'Beta', 'beta')
        self.assertEqual(BETA_ROWS, beta['tables'])
        self.assertEqual('Everything waiting on you across 4 active project(s). The task lists below show Beta only.', beta['lede'])

    def test_showing_line_iff_filtered(self):
        """C3: the Showing line is there exactly when a filter is set."""
        walk = self.seen('walk')
        for step, shown in (('start', 0), ('alpha', 1), ('beta', 1), ('delta', 1), ('all', 0), ('unpressed', 0), ('selectAll', 0)):
            self.assertEqual(shown, len((walk.get(step) or {}).get('showing') or []), step)
        self.assertEqual(0, len(self.seen('disclosure')['other']['open']['showing']))

    def test_whole_counts_named_under_filter(self):
        walk = self.seen('walk')
        beta = walk.get('beta') or {}
        self.assertFiltered(beta, 'Beta', 'beta')
        self.assertEqual(['11', 'wait on you, all projects'], beta['key'])
        self.assertEqual(['a2', 'Open the oldest review (all projects)'], beta['next'])
        self.assertEqual(['11', 'wait on you'], walk['all']['key'])

    def test_attention_panels_stay_whole_under_filter(self):
        """Only the three task tables narrow: everything else is what the unfiltered page shows."""
        walk = self.seen('walk')
        start, beta = walk.get('start') or {}, walk.get('beta') or {}
        self.assertFiltered(beta, 'Beta', 'beta')
        self.assertEqual(['a9', 'b9'], beta['waiting'])
        self.assertEqual(start['navCounts'][:4], beta['navCounts'][:4])
        self.assertEqual(['2', '1', '9', '2 need you'], beta['navCounts'][:4])
        self.assertEqual(start['order'], beta['order'])

    def test_empty_filtered_table_names_project(self):
        """C5: a read project with no rows shows each slot's empty line, a count of 0 and the project."""
        delta = self.seen('walk').get('delta') or {}
        self.assertFiltered(delta, 'Delta', 'delta')
        self.assertEqual({}, delta['tables'])
        self.assertEqual([{'text': text + ' in Delta. 0 in Delta', 'count': ['0 in Delta']}
                          for text in ('No revisions requested', 'Nothing to review', 'Nothing assigned')], delta['emptyLines'])
        self.assertIsNone(delta['unread'])

    def test_cut_read_is_never_shown_as_none(self):
        """A truncated answer may lack the project's rows: the filtered lists say so and link to its Tasks."""
        seen = self.seen('cut')
        delta, alpha = seen.get('delta') or {}, seen.get('alpha') or {}
        self.assertFiltered(alpha, 'Alpha', 'alpha')
        for look, name, pid in ((delta, 'Delta', 'delta'), (alpha, 'Alpha', 'alpha')):
            self.assertEqual([['My work could not list everything, so %s may have more than is shown here. Open %s\'s Tasks page.' % (name, name),
                               ['#/p/' + pid]]], look['cut'])
        self.assertEqual([text + ' in Delta among the tasks read. 0 in Delta' for text in
                          ('No revisions requested', 'Nothing to review', 'Nothing assigned')], [e['text'] for e in delta['emptyLines']])
        self.assertEqual([], seen['all']['cut'])
        self.assertEqual([], self.seen('walk')['delta']['cut'])

    def test_project_with_rows_in_the_answer_was_read(self):
        """The project list can be older than the work read: rows in the answer prove their project was read."""
        look = self.seen('joined')
        self.assertFiltered(look, 'Beta', 'beta')
        self.assertEqual(BETA_ROWS, look['tables'])
        self.assertIsNone(look['unread'])

    def test_project_in_one_list_of_the_answer_was_read(self):
        """F4: a joined project only in to_review, or only in waiting_on_you (items or silent), was read as well."""
        seen = self.seen('joinedOneList')
        for case in ('to_review', 'waiting_items', 'waiting_silent'):
            look = seen.get(case) or {}
            self.assertIsNone(look.get('unread'), case)
            self.assertFiltered(look, 'Newly Joined', 'newly')
            self.assertIn(['newly', 'Newly Joined'], self.options(look), case)
            self.assertEqual({'Waiting for your review': {'count': '1 in Newly Joined', 'rows': ['n1']}} if case == 'to_review' else {},
                             look['tables'], case)
            self.assertEqual(2 if case == 'to_review' else 3, len(look['emptyLines']), case)

    def test_show_all_projects_restores_base(self):
        walk = self.seen('walk')
        self.assertTrue(walk.get('pressedShowAll'), 'no "show all projects"')
        self.assertEqual('#/', walk['all']['hash'])
        self.assertSameBytes(walk['startWhole'], walk['allWhole'], 'after show all projects')

    def test_redraw_makes_no_request(self):
        walk = self.seen('walk')
        self.assertTrue(walk.get('pressedShowAll') and walk.get('choseBeta'), 'the filter was never set')
        self.assertEqual([], walk['log'])

    def test_filter_sends_nothing_new(self):
        """A page loaded filtered makes the unfiltered page's requests: no project= anywhere."""
        for role in ROLES:
            seen = (self.seen('roles')).get(role) or {}
            self.assertEqual(['Showing: tasks in Alpha · ' + OTHERS], seen.get('loadedShowing'), role)
            self.assertEqual(golden()['variants']['owner/complete']['requests'], seen['loadedFiltered'], role)

    def test_url_project_wins(self):
        seen = self.seen('urlWins')
        self.assertFiltered(seen.get('look') or {}, 'Beta', 'beta')
        self.assertEqual(BETA_ROWS, seen['look']['tables'])
        self.assertEqual('true', self.button(seen['look'], 'Only Beta')['pressed'])

    def test_refresh_keeps_the_filter(self):
        seen = self.seen('refresh')
        self.assertFiltered(seen.get('look') or {}, 'Beta', 'beta')
        self.assertEqual(['GET /v1/me/contributions?limit=50', 'GET /v1/me/work'], seen['log'])

    def test_my_work_never_writes_remembered(self):
        """[guard] C3: My work, filtered or not, leaves the remembered project alone."""
        self.assertEqual([], self.seen('walk')['stored'])
        self.assertEqual([], self.seen('urlWins')['stored'])
        self.assertEqual([], self.seen('walk')['removed'])
        self.assertEqual([], self.seen('urlWins')['removed'])
        self.assertEqual('alpha', self.seen('urlWins')['remembered'])

    def test_redraw_leaves_the_other_tabs_project(self):
        """F3: another tab remembered a project since: toggles and redraws neither forget it nor rename the chip."""
        seen = self.seen('twoTabs')
        idle = ['Only Alpha', 'Other project…']
        for other in ('newly', 'beta'):
            got = seen.get(other) or {}
            self.assertEqual([True] * 5, [step['did'] for step in got['steps']], other)
            self.assertEqual([other] * 5, [step['stored'] for step in got['steps']], other)
            self.assertEqual(([], []), (got['sets'], got['removes']), other)
            self.assertEqual([idle, idle, ['Only Alpha', 'change', 'show all projects'],
                              ['Only Beta', 'change', 'show all projects'], idle], [step['labels'] for step in got['steps']], other)

    def test_switch_from_my_work_drops_filter(self):
        """[guard] The rail's switcher opens the project, with none of My work's query."""
        self.assertEqual('#/p/beta', self.seen('switchProject')['hash'])

    def test_project_all_encoding(self):
        """id:all is the project whose id is `all`; all is no filter (People's own encoding)."""
        seen = self.seen('encoding')
        by_url = seen.get('byUrl') or {}
        self.assertEqual(['Showing: tasks in Everything · ' + OTHERS], by_url.get('showing'))
        self.assertEqual('id:all', by_url['select']['value'])
        self.assertEqual([], seen['plain']['showing'])
        self.assertFiltered(seen['byChip'], 'Everything', 'id%3Aall')


class WhatMyWorkDidNotRead(Case):
    NAMES = {'nonmember': 'Zeta', 'pastBound': 'Project 51', 'unavailable': 'Gamma', 'archived': 'Omega', 'unknown': 'ghost'}
    PIDS = {'nonmember': 'zeta', 'pastBound': 'p51', 'unavailable': 'gamma', 'archived': 'omega', 'unknown': 'ghost'}

    def test_unread_project_is_named_not_empty(self):
        seen = self.seen('unread')
        for case, name in self.NAMES.items():
            look = (seen.get(case) or {}).get('byUrl') or {}
            self.assertEqual(['Showing: tasks in %s (not read by My work) · %s' % (name, OTHERS)], look.get('showing'), case)
            self.assertIsNotNone(look['unread'], case)
            self.assertEqual(({}, []), (look['tables'], look['emptyLines']), case)
            self.assertIn('which My work did not read', look['lede'], case)
            # the incomplete read's own banner stays above it (the line itself is a banner too)
            self.assertEqual(2 if case == 'unavailable' else 1, look['banner'], case)

    def test_unread_page_has_no_review_note(self):
        """F5: the note is about the review list; a page without that list does not carry it."""
        seen = self.seen('unread')
        for case in ('unavailable', 'archived', 'unknown'):   # read as an owner, whose answer has the note
            self.assertEqual((0, 1), (seen[case]['byUrl']['reviewNotes'], seen[case]['back']['reviewNotes']), case)
        self.assertEqual(1, self.seen('walk')['alpha']['reviewNotes'])

    def test_unread_reason_per_case(self):
        """C3: each case says its own true reason, and links to the project's Tasks where there is one."""
        want = {
            'nonmember': 'My work reads only projects you are a member of, so it has no tasks for Zeta here. Open Zeta\'s Tasks page.',
            'pastBound': 'My work read your first 50 projects; Project 51 is not among them. Open Project 51\'s Tasks page.',
            'unavailable': 'Gamma could not be read just now. Open Gamma\'s Tasks page.',
            'archived': 'My work does not read archived projects. Open Omega\'s Tasks page.',
            'unknown': 'ghost is not one of your projects.'}
        seen = self.seen('unread')
        for case, text in want.items():
            unread = ((seen.get(case) or {}).get('byUrl') or {}).get('unread') or {}
            self.assertEqual(text, unread.get('text'), case)
            links = [] if case == 'unknown' else [['#/p/' + self.PIDS[case], 'Open %s\'s Tasks page.' % self.NAMES[case]]]
            self.assertEqual(links, unread['links'], case)

    def test_unusable_project_is_not_linked(self):
        """F7: a project that cannot be opened keeps its reason and gets no link."""
        self.assertEqual({'text': 'Gamma could not be read just now.', 'links': []}, self.seen('unusable').get('unread'))

    def test_unread_project_option(self):
        """C4: the select alone, its extra option selected, no `Only X`; the select returns to all."""
        seen = self.seen('unread')
        for case, name in self.NAMES.items():
            got = seen.get(case) or {}
            look = got.get('byUrl') or {}
            selected = [o[:2] for o in (look.get('select') or {}).get('options') or [] if o[2]]
            self.assertEqual([[self.PIDS[case], name + ' (not read by My work)']], selected, case)
            self.assertFalse(look['select']['hidden'], case)
            self.assertEqual(['change', 'show all projects'], self.labels(look), case)
            self.assertTrue(got['returned'], case)
            self.assertEqual(('#/', [], []), (got['back']['hash'], got['back']['showing'], got['log']), case)
            self.assertNotIn(name + ' (not read by My work)', [t for _, t in self.options(got['back'])], case)
        self.assertFiltered(seen['ghostToBeta'], 'Beta', 'beta')
        self.assertSameBytes(self.seen('walk')['startWhole'], seen['ghostToAll'], 'back from an unread project')

    def assertNotOffered(self, case):
        """The remembered project `case` is outside the read set: no chip for it, and the select does not list it."""
        look = (self.seen('unread').get(case) or {}).get('remembered') or {}
        self.assertEqual(['Filter by project…'], self.labels(look), case)
        self.assertNotIn(self.PIDS[case], [value for value, _ in self.options(look)], case)
        return self.options(look)

    def test_chip_offers_only_member_projects(self):
        self.assertEqual(READ, self.assertNotOffered('nonmember'))

    def test_chip_skips_unavailable(self):
        self.assertEqual([o for o in READ if o[0] != 'gamma'], self.assertNotOffered('unavailable'))

    def test_chip_skips_archived(self):
        self.assertEqual(READ, self.assertNotOffered('archived'))

    def test_chip_skips_projects_past_the_bound(self):
        options = self.assertNotOffered('pastBound')
        self.assertEqual(51, len(options))
        self.assertEqual(['p50', 'Project 50'], options[-1])
        self.assertEqual(['Showing: tasks in Project 50 · ' + OTHERS], self.seen('unread')['p50']['showing'])

    def test_bound_equals_server_constant(self):
        server = re.findall(r'^ME_WORK_MAX_PROJECTS = (\d+)', (ROOT / 'http_service.py').read_text(encoding='utf-8'), re.M)
        web = re.findall(r'^const ME_WORK_MAX_PROJECTS = (\d+);', (WEB / 'views' / 'work.js').read_text(encoding='utf-8'), re.M)
        self.assertEqual(1, len(server))
        self.assertEqual(server, web)


class TheStyleRules(Case):
    """The two rules the control needs of web/css/app.css; tests/test_look_522s5.py measures the first in a browser."""

    def rule(self, selector):
        css = CSS.read_text(encoding='utf-8')
        found = re.findall(r'^%s \{ (.*?) \}$' % re.escape(selector), css, re.M)
        self.assertEqual(1, len(found), selector)
        return css, dict(part.split(': ', 1) for part in found[0].rstrip(';').split('; '))

    def test_select_never_outgrows_its_row(self):
        """F1: a select as wide as its longest project name still ends at the page's edge."""
        self.assertEqual({'width': 'auto', 'max-width': '100%', 'min-width': '0'}, self.rule('.filters select')[1])

    def test_pressed_only_button_looks_pressed(self):
        """F2: the pressed `Only X` has its own look, after .seg's rule, from tokens the page already has."""
        css, rule = self.rule('.filters button[aria-pressed="true"]')
        self.assertEqual({'background': 'var(--accent-soft)', 'border-color': 'var(--accent)', 'color': 'var(--ink)'}, rule)
        self.assertLess(css.index('.seg button[aria-pressed="true"]'), css.index('.filters button[aria-pressed="true"]'))
        for value in rule.values():
            self.assertIn(value[4:-1] + ':', css)


class ClientAccessMatrix(Case):
    def test_access_matrix_client_requests(self):
        """Each role: the same requests with the filter off, on, changed and cleared. A view filter is no permission."""
        roles = self.seen('roles')
        for role in ROLES:
            seen = roles.get(role) or {}
            self.assertTrue(seen.get('on') and seen.get('changed') and seen.get('cleared'), 'the filter was not reached as ' + role)
            self.assertEqual(('#/?project=alpha', '#/?project=beta', '#/'), (seen['onHash'], seen['changedHash'], seen['clearedHash']), role)
            self.assertEqual(golden()['variants']['owner/complete']['requests'], seen['off'], role)
            self.assertEqual([], seen['log'], role)
            self.assertEqual(seen['off'], seen['loadedFiltered'], role)


if __name__ == '__main__':
    unittest.main()
