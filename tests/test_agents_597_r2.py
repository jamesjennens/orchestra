"""kittrial-5bb.597 slice 1, round 2: the reviewer's findings F1 to F6 (tests/web_agents_597_r2.mjs, tests/web_dom_shim.mjs).

F1  a one-time secret on screen is never removed by another action: a set-up without a secret is refused with a visible
    line, and a second new secret waits until the first is dismissed;
F2  after a failed read the error stands: a search or a filter does not bring back the rows of the read before it;
F3  a redraw while "Extend selected" runs keeps the progress and the controls disabled, and no key is sent twice;
F4  Escape inside the panel is left alone while text is being composed, once handled, and under a dialog;
F5  a search written before the URL's agent could open keeps that agent in the URL (the reviewer's mutant M8);
F6  a click beside a row's tick box is not a click on the row.
The classes named Characterisation pass at 8b7f9047 too; every other test fails there by assertion.
KITTRIAL_597_WEB, when set, names another tree's web/js (failing first, mutants).
"""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_597_WEB') or TESTS.parent / 'web' / 'js')
_RESULT = None


def seen(case, name):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_agents_597_r2.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri()],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
        case.assertEqual(0, done.returncode, done.stderr.decode('utf-8', 'replace')[-3000:])
        _RESULT = json.loads(done.stdout.decode('utf-8').strip().splitlines()[-1])
    if _RESULT['errors'].get(name):
        case.fail('section %s failed: %s' % (name, _RESULT['errors'][name]))
    return _RESULT[name]


class ASecretOnScreen(unittest.TestCase):
    maxDiff = None

    def test_another_agents_set_up_never_takes_a_secret_off_the_screen(self):
        got = seen(self, 'reopen')
        self.assertEqual((1, {'first': True, 'wizards': 1}), (got['posted'], got['before']))
        self.assertEqual({'first': True, 'wizards': 1}, got['after'])
        self.assertEqual(1, len(got['refused']), got['refused'])
        self.assertIn('Two', got['refused'][0])
        self.assertEqual({'first': False, 'wizards': 0}, got['dismissed'])
        self.assertEqual({'wizards': 1, 'forTwo': True}, got['askedAgain'])         # dismissed: the set-up opens again

    def test_a_second_new_secret_waits_for_the_first_to_be_dismissed(self):
        got = seen(self, 'two')
        self.assertEqual([1, 1], got['posted'])
        self.assertEqual({'first': True, 'second': False, 'wizards': 1}, got['both'])
        self.assertTrue(got['said'])
        self.assertEqual({'first': False, 'second': True, 'wizards': 1}, got['next'])
        self.assertEqual({'first': False, 'second': False, 'wizards': 0}, got['end'])

    def test_a_waiting_secret_whose_page_was_left_is_told_and_never_mounted(self):
        self.assertEqual({'first': False, 'second': False, 'wizards': 0, 'told': 1}, seen(self, 'waitingLeft'))


class AfterAFailedRead(unittest.TestCase):
    def test_a_search_leaves_the_error_and_brings_back_no_old_row(self):
        got = seen(self, 'failed')
        error = {'error': True, 'rows': 0, 'audit': 0, 'panels': 0}
        self.assertEqual(error, got['atOnce'])
        self.assertEqual(error, got['searched'])
        self.assertEqual({'q': 'Two', 'agent': 'agt_two'}, got['query'])
        self.assertEqual({'error': False, 'rows': 1, 'audit': 1, 'panels': ['agt_two'], 'names': ['agt_two'], 'query': {'q': 'Two', 'agent': 'agt_two'}}, got['again'])


class ABatchOnItsWay(unittest.TestCase):
    maxDiff = None

    def test_a_redraw_keeps_the_progress_and_no_key_is_sent_twice(self):
        got = seen(self, 'batch')
        self.assertEqual({'agt_a-k': 1, 'agt_b-k': 1, 'agt_c-k': 1}, got['posts'])
        for when in ('started', 'sorted', 'filtered'):
            with self.subTest(when=when):
                self.assertEqual((True, True), (got[when]['selected'], got[when]['expiring']))
                self.assertEqual(1, len(got[when]['progress']))
                self.assertRegex(got[when]['progress'][0], r'^Extending \d of 3…$')
        self.assertEqual(1, got['noRows'])                              # a filter that hides every row hides no progress
        self.assertEqual({'progress': [], 'selected': True, 'expiring': False, 'extended': 3, 'label': 'Extend selected (0)'}, got['end'])


class EscapeAndClicks(unittest.TestCase):
    def test_escape_in_the_panel_is_left_to_the_input_method_and_to_a_dialog(self):
        got = seen(self, 'escape')
        for case in ('composing', 'prevented', 'dialog'):
            with self.subTest(case=case):
                self.assertEqual(['agt_one'], got[case])
        self.assertEqual([], got['plain'])

    def test_a_click_beside_the_tick_box_does_not_open_the_row(self):
        self.assertEqual({'padding': [], 'owner': ['agt_one']}, seen(self, 'padding'))


class CharacterisationOfRoundOne(unittest.TestCase):
    def test_a_redraw_a_filter_or_a_panel_switch_leaves_a_secret_on_screen(self):
        self.assertEqual({'sort': True, 'panel': True, 'filter': True, 'search': True}, seen(self, 'kept'))

    def test_a_search_before_the_first_read_keeps_the_urls_agent(self):
        # F5: kills `agent: panelId` in syncQuery.
        got = seen(self, 'firstRead')
        self.assertEqual((0, {'q': 'Two', 'agent': 'agt_two'}), (got['rows'], got['query']))
        self.assertEqual(['agt_two'], got['panels'])

    def test_a_refused_key_may_be_sent_again(self):
        self.assertEqual({'posts': {'agt_a-k': 2}, 'expiring': False}, seen(self, 'refusedKey'))


if __name__ == '__main__':
    unittest.main()
