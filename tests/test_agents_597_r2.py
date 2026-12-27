"""kittrial-5bb.597 slice 1, round 2: the reviewer's findings F1 to F6 (tests/web_agents_597_r2.mjs, tests/web_dom_shim.mjs).

F1  a one-time secret on screen is never removed by another action: a set-up without a secret is refused with a visible
    line, and a second new secret waits until the first is dismissed;
F2  after a failed read the error stands: a search or a filter does not bring back the rows of the read before it;
F3  a redraw while "Extend selected" runs keeps the progress and the controls disabled, and no key is sent twice;
F4  Escape inside the panel is left alone while text is being composed, once handled, and under a dialog;
F5  a search written before the URL's agent could open keeps that agent in the URL (the reviewer's mutant M8);
F6  a click beside a row's tick box is not a click on the row.
Round 4 (RULING-k597s1-r4.md) adds D1, three or more new secrets are each shown in turn, and D3, one test for each mutant
that survived the outside review. Its D1 tests fail at a3293c50; its Characterisation tests pass there.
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


def step(*names):
    """One wizard with one secret, naming its own agent and no other; nothing at all when no name is given."""
    return {'wizards': len(names), 'secrets': list(names), 'named': list(names)}


class EverySecretInItsTurn(unittest.TestCase):
    """Round 4, D1: opening one waiting secret threw away those behind it, with a false "you left Agents"."""
    maxDiff = None

    def three(self, name):
        got = seen(self, name)
        self.assertEqual([1, 1, 1], got['posted'])
        self.assertEqual([step('Ash'), step('Birch'), step('Cedar'), step()], got['steps'])
        self.assertEqual([], got['left'])

    def test_three_secrets_dismissed_with_done_are_each_shown_once(self):
        self.three('threeDone')

    def test_three_secrets_dismissed_with_escape_are_each_shown_once(self):
        self.three('threeEscape')

    def test_three_secrets_whose_dialog_closes_itself_are_each_shown_once(self):
        self.three('threeClosed')

    def test_two_more_secrets_that_arrive_during_the_second_are_shown_too(self):
        got = seen(self, 'bursts')
        self.assertEqual([1, 1, 1, 1], got['posted'])
        self.assertEqual(step('Birch'), got['arrived'])
        self.assertEqual([step('Ash'), step('Birch'), step('Cedar'), step('Dogwood'), step()], got['steps'])
        self.assertEqual([], got['left'])


class CharacterisationOfRoundTwo(unittest.TestCase):
    """Round 4, D3: these pass at a3293c50 too. Each kills one mutant that survived the outside review."""
    maxDiff = None

    def test_a_changed_hash_alone_mounts_no_waiting_secret_and_tells_the_person(self):
        # M1: showWaitingSecret() without its isCurrent().
        got = seen(self, 'hashLeft')
        self.assertEqual((step('Ash'), 1), (got['before'], got['listening']))
        self.assertEqual(step(), got['after'])
        self.assertEqual(1, len(got['left']), got['left'])
        self.assertIn('New secret issued for Birch, but you left Agents', got['left'][0])

    def test_closing_the_wizards_on_the_agents_page_mounts_nothing(self):
        # M2: closeSetupWizard() disposes of the wizards before it empties the queue.
        got = seen(self, 'closedHere')
        self.assertEqual((step('Ash'), '#/agents'), (got['before'], got['hash']))
        self.assertEqual(step(), got['after'])

    def test_a_wizard_without_a_secret_can_be_replaced(self):
        # M3: shownSecretStays() asks whether a wizard is open, not whether it holds a secret.
        got = seen(self, 'secretless')
        self.assertEqual({'wizards': 1, 'agents': ['Ash']}, got['first'])
        self.assertEqual({'wizards': 1, 'agents': ['Birch']}, got['second'])
        self.assertEqual(step('Cedar'), got['secret'])
        self.assertEqual([], got['refused'])

    def test_two_batches_confirmed_while_both_ask_send_each_key_once(self):
        # M6: bulkExtend() without its second look at `extending`.
        for name in ('bothUpperFirst', 'bothLowerFirst'):
            with self.subTest(order=name):
                self.assertEqual({'asked': 2, 'keys': [3, 3], 'open': 0, 'posts': {'agt_a-k': 1, 'agt_b-k': 1, 'agt_c-k': 1}}, seen(self, name))


if __name__ == '__main__':
    unittest.main()
