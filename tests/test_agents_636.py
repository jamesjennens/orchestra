"""kittrial-5bb.636: the Agents page stopgap before .630 (plan VERIFIED with conditions, 2026-12-02 05:07Z).

web/js/views/agents.js runs under Node (tests/web_agents_636.mjs, with tests/web_dom_shim.mjs) against a stubbed
GET /v1/agents that pages by limit and cursor as the route does (MAX_PAGE 100, http_service.py:127) and records
every request. One run gives all observations; each rule has its own named test.

The rules:
- 1a: the page reads the route's maximum page, 100, in one request per page; nothing else lists agents.
- 1b: Owner defaults to All, for a superuser and for anyone else. All renders exactly what the server returned for
  the caller: no owner parameter, no other read. Mine is one click away and the Showing line names it.
- 1c: where the list has more than one page, the count line and its Previous/Next controls are at the top as well
  as the bottom.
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
        self.assertEqual(['14 shown of 14 agents'], got['pagers'])
        self.assertEqual([[]], got['buttons'])
        self.assertIsNone(got['showing'])

    def test_one_list_read_at_the_routes_maximum_page(self):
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
        self.assertIn('12 shown', got['pagers'][-1])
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
        self.assertEqual(['3 shown of 3 agents'], got['pagers'])


    def test_a_member_choosing_online_writes_only_online_and_reads_nothing_more(self):
        # r2, codexrev mutant M4 (Mine forced for a member with no owner in the query): the three member-owned rows
        # look the same under Mine and All, so only the written query tells them apart.
        got = seen(self, 'memberOnline')
        self.assertEqual({'online': 'online'}, got['written'])
        self.assertEqual([PAGE], got['reads'])

    def test_an_owner_from_page_one_keeps_its_name_after_next(self):
        # r2, codexrev SHOULD: the name is kept with the id when first seen; no extra request.
        got = seen(self, 'ownerAcrossPages')
        self.assertEqual(['One owner…', 'First Page Owner', 'Cora Lee'], got['first'])
        self.assertEqual(['One owner…', 'First Page Owner', 'Cora Lee'], got['next'])
        self.assertEqual((21, 2), (got['cards'], got['reads']))


class TheCountAndNextAreAtTheTopToo(unittest.TestCase):
    def test_a_clipped_first_page_has_the_count_and_next_at_the_top_and_the_bottom(self):
        got = seen(self, 'hundredTwenty')
        self.assertEqual(100, got['cards'])
        self.assertEqual(['top', 'bottom'], got['placement'])
        self.assertEqual(['100 shown of 120 agents'] * 2, got['pagers'])
        self.assertEqual([['Next agents']] * 2, got['buttons'])
        self.assertEqual([PAGE], got['reads'])

    def test_the_top_next_reads_the_next_page_and_the_last_page_keeps_previous_at_the_top(self):
        got = seen(self, 'hundredTwentyNext')
        self.assertEqual(20, got['cards'])
        self.assertEqual(['20 shown of 120 agents'] * 2, got['pagers'])
        self.assertEqual([['Previous agents']] * 2, got['buttons'])
        self.assertEqual([PAGE, dict(PAGE, cursor='100')], got['reads'])

    def test_one_page_has_one_count_line_at_the_bottom(self):
        self.assertEqual(['bottom'], seen(self, 'fourteen')['placement'])


class NoNullText(unittest.TestCase):
    def test_the_rendered_page_never_says_null(self):
        # superuser, member, superuser with the audit box ticked, a clipped 120-agent page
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


if __name__ == '__main__':
    unittest.main()
