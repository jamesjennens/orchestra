"""kittrial-5bb.636: the Agents page stopgap before .630 (plan VERIFIED with conditions, 2026-12-02 05:07Z).

web/js/views/agents.js runs under Node (tests/web_agents_636.mjs, with tests/web_dom_shim.mjs) against a stubbed
GET /v1/agents that pages by limit and cursor as the route does (MAX_PAGE 100, http_service.py:127) and records
every request. One run gives all observations; each rule has its own named test.

The rules:
- 1a: the page reads the route's maximum page, 100, in one request per page; nothing else lists agents.
- 1b: Owner defaults to All, for a superuser and for anyone else. All renders exactly what the server returned for
  the caller: no owner parameter, no other read. Mine is one click away and the Showing line names it.
- 1c: the count line is at the top as well as the bottom. Since kittrial-5bb.630 the page reads the whole list
  (every server page, limit 100), so there is no Previous/Next; a 120-agent list shows 120 rows.
- 2: the rendered page never contains the text "null" (superuser, member, audit box, a clipped page).
- 3: the attention chip in an agent card's head never wraps (CSS pin here; measured in a browser in
  tests/test_agents_636_look.py).

KITTRIAL_636_WEB, when set, names another tree's web/js to run against (failing first on the base, mutants).
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
WEB = Path(os.environ.get('KITTRIAL_636_WEB') or ROOT / 'web' / 'js')
CSS = WEB.parent / 'css' / 'app.css'
_RESULT = None
PAGE = {'limit': '100', 'unconfirmed': 'false'}


def observations(case):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = subprocess.run(
            [node, str(TESTS / 'web_agents_636.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
             (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri()],
            capture_output=True, text=True, timeout=300)
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    return _RESULT


def seen(case, key):
    out = observations(case)
    for name, error in out.get('errors', {}).items():
        if key.startswith(name):
            case.fail('section %s failed: %s' % (name, error))
    return out.get(key)


class NoHiddenAgents(unittest.TestCase):
    def test_fourteen_agents_of_two_owners_are_all_on_the_first_page_by_default(self):
        got = seen(self, 'fourteen')
        self.assertEqual(14, got['cards'])
        self.assertEqual(['usr_admin', 'usr_cora'], got['owners'])
        # kittrial-5bb.630: the count line is "N agents" (nothing hidden) and sits top and bottom.
        self.assertEqual(['14 agents'] * 2, got['pagers'])
        self.assertEqual([[], []], got['buttons'])
        self.assertIsNone(got['showing'])

    def test_one_list_read_at_the_routes_maximum_page(self):
        # kittrial-5bb.630: one request per server page; 14 and 3 agents are one page, so exactly one request.
        self.assertEqual([PAGE], seen(self, 'fourteen')['reads'])
        self.assertEqual([PAGE], seen(self, 'member')['reads'])

    def test_owner_all_is_the_default_and_is_not_written(self):
        got = seen(self, 'fourteen')
        self.assertEqual(('true', 'false'), (got['allPressed'], got['minePressed']))
        self.assertEqual([], got['writes'])
        self.assertEqual('all', seen(self, 'defaultOwner'))
        self.assertNotIn('owner', seen(self, 'allQuery'))

    def test_mine_is_one_click_away_named_in_showing_and_survives_a_reload(self):
        got = seen(self, 'fourteenMine')
        self.assertEqual(12, got['cards'])
        self.assertIn('your agents', got['showing'] or '')
        self.assertEqual({'owner': 'mine'}, (got['written'] or {}).get('params'))
        # kittrial-5bb.630: the count line now reads "S of N agents shown".
        self.assertEqual(['12 of 14 agents shown'] * 2, got['pagers'])
        self.assertEqual(12, seen(self, 'fourteenMineReload'))
        self.assertEqual('mine', seen(self, 'mineOwner'))
        self.assertEqual('mine', seen(self, 'mineQuery').get('owner'))

    def test_the_owner_select_names_the_other_owner_without_another_read(self):
        # The merge onto .596 r2 keeps loaded.owners for this select (a plain s3 + .596 merge throws here).
        self.assertEqual(['One owner…', 'Cora Lee'], seen(self, 'fourteen')['ownerOptions'])
        self.assertEqual([PAGE], seen(self, 'fourteen')['reads'])

    def test_a_member_sees_exactly_what_the_server_returned(self):
        got = seen(self, 'member')
        self.assertEqual(got['returned'], got['cards'])
        self.assertEqual([], got['writes'])
        self.assertIsNone(got['showing'])
        self.assertEqual(['3 agents'] * 2, got['pagers'])  # kittrial-5bb.630: new count wording, top and bottom


    def test_a_member_choosing_online_writes_only_online_and_reads_nothing_more(self):
        # r2, codexrev mutant M4 (Mine forced for a member with no owner in the query): the three member-owned rows
        # look the same under Mine and All, so only the written query tells them apart.
        got = seen(self, 'memberOnline')
        self.assertEqual({'online': 'online'}, got['written'])
        self.assertEqual([PAGE], got['reads'])

    def test_an_owner_from_the_first_page_keeps_its_name_in_the_whole_list(self):
        # .636 r2 SHOULD, carried into .630: with load-all there is no Next; the owner of the first 100 rows is
        # still named, not shown by id, once both reads are in.
        got = seen(self, 'ownerAcrossPages')
        self.assertEqual(['One owner…', 'First Page Owner', 'Cora Lee'], got['options'])
        self.assertEqual((121, 2), (got['cards'], got['reads']))


class TheCountAndNextAreAtTheTopToo(unittest.TestCase):
    def test_more_than_one_server_page_is_read_whole_with_the_count_at_the_top_and_the_bottom(self):
        # kittrial-5bb.630: the page follows next_cursor to the end (limit 100, then cursor 100), shows all 120 rows,
        # has the count line top and bottom and no Next/Previous button.
        got = seen(self, 'hundredTwenty')
        self.assertEqual(120, got['cards'])
        self.assertEqual(['top', 'bottom'], got['placement'])
        self.assertEqual(['120 agents'] * 2, got['pagers'])
        self.assertEqual([[], []], got['buttons'])
        self.assertEqual([PAGE, dict(PAGE, cursor='100')], got['reads'])
        self.assertEqual(0, seen(self, 'hundredTwentyNext')['nextButtons'])

    def test_the_count_line_is_at_the_top_and_the_bottom(self):
        # kittrial-5bb.630: was "one page has one count line at the bottom"; the table has both, always.
        self.assertEqual(['top', 'bottom'], seen(self, 'fourteen')['placement'])


class NoNullText(unittest.TestCase):
    def test_the_rendered_page_never_says_null(self):
        # superuser, member, superuser with the audit box ticked, a 120-agent (two server pages) page
        self.assertEqual([0, 0, 0, 0], seen(self, 'nullTexts'))
        self.assertTrue(seen(self, 'auditNote'))


class TheAttentionChipNeverWraps(unittest.TestCase):
    def test_the_card_heads_chip_is_one_line_and_the_global_chip_rule_is_unchanged(self):
        css = CSS.read_text(encoding='utf-8')
        rule = re.search(r'\.agent-head\s*>\s*\.chip\s*\{([^}]*)\}', css)
        self.assertIsNotNone(rule, '.agent-head > .chip rule')
        body = re.sub(r'\s+', ' ', rule.group(1))
        for declaration in ('white-space: nowrap', 'flex: none', 'overflow-wrap: normal'):
            self.assertIn(declaration, body)
        # The global .chip still wraps, for table cells (web/css/app.css .chip).
        chip = re.search(r'(?m)^\.chip\s*\{([^}]*)\}', css).group(1)
        self.assertIn('white-space: normal', chip)
        self.assertIn('overflow-wrap: anywhere', chip)
        # The heading beside it shrinks instead of pushing the chip out of the card.
        self.assertRegex(css, r'\.agent-head\s*>\s*div:first-child\s*\{[^}]*min-width:\s*0')


    def test_the_status_badge_has_a_minimum_width_in_the_card_and_the_table(self):
        # kittrial-5bb.630 J4(b): James saw 'Blo / cke / d', one word over three lines. nowrap and a minimum width
        # of its own content, wherever the badge sits.
        css = CSS.read_text(encoding='utf-8')
        for selector in (r'\.agent-head\s*>\s*\.chip', r'\.agent-table\s+\.chip'):
            rule = re.search(selector + r'\s*\{([^}]*)\}', css)
            self.assertIsNotNone(rule, selector)
            body = re.sub(r'\s+', ' ', rule.group(1))
            self.assertIn('white-space: nowrap', body, selector)
            self.assertIn('min-width: max-content', body, selector)

if __name__ == '__main__':
    unittest.main()
