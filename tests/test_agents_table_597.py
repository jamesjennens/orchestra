"""kittrial-5bb.597 slice 1: the Agents table with a side panel (tests/web_agents_table_597.mjs, tests/web_dom_shim.mjs).

The plan (PLAN-597.md section 7.1) with the coordinator's corrections and rulings:
- the open agent, the sort and the search live in the query beside the filters; none of them wipes another, and an
  untouched page writes nothing. The search is written 250 ms after the last key; the rows change at once;
- a click anywhere on a row that is not a control opens its panel; the table is never rebuilt for it;
- Escape closes the panel from anywhere, except under an open dialog; the arrow keys move the focus and read nothing;
- a panel whose row a filter hides stays open and says so (Q3); Work & claims shows counts, never a task (Q2);
- machine and notes stay the owner's alone, in the sort too (Q5);
- no action changes hands: ACCESS below lists each one and who is offered it.
The classes named Characterisation pin what 54b3f6e0 already does; every other test fails there by assertion.
KITTRIAL_597_WEB, when set, names another tree's web/js (failing first on the base, mutants).
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_597_WEB') or TESTS.parent / 'web' / 'js')
_RESULT = None


def seen(case, key, section=None):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_agents_table_597.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri()],
                              capture_output=True, text=True, timeout=300)
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    error = _RESULT['errors'].get(section or key)
    if error:
        case.fail('section %s failed: %s' % (section or key, error))
    return _RESULT.get(key)


class SortingInTheQuery(unittest.TestCase):
    #: column: (ascending, descending). A missing value is last both ways; ties go by name.
    ORDER = {
        'name': (['ash', 'birch', 'cedar', 'dogwood'], ['dogwood', 'cedar', 'birch', 'ash']),
        'owner': (['ash', 'dogwood', 'birch', 'cedar'], ['cedar', 'birch', 'ash', 'dogwood']),
        'projects': (['cedar', 'ash', 'birch', 'dogwood'], ['dogwood', 'birch', 'ash', 'cedar']),
        'machine': (['dogwood', 'ash', 'birch', 'cedar'], ['ash', 'dogwood', 'birch', 'cedar']),
        'seen': (['birch', 'dogwood', 'ash', 'cedar'], ['ash', 'dogwood', 'birch', 'cedar']),
        'keys': (['cedar', 'ash', 'birch', 'dogwood'], ['dogwood', 'birch', 'ash', 'cedar']),
        # error, then changes-requested, working, idle: by what needs the reader first, not by the server's words.
        'state': (['cedar', 'dogwood', 'birch', 'ash'], ['ash', 'birch', 'dogwood', 'cedar']),
        'expires': (['birch', 'ash', 'dogwood', 'cedar'], ['dogwood', 'ash', 'birch', 'cedar']),
    }

    def test_sorting_all_columns_and_url_round_trip(self):
        got = seen(self, 'sorting')
        self.assertEqual({'rows': self.ORDER['expires'][0], 'aria': 'ascending', 'writes': 0}, got['atLoad'])
        for column, orders in self.ORDER.items():
            for turn, direction, rows in (('first', 'ascending', orders[0]), ('second', 'descending', orders[1])):
                with self.subTest(column=column, direction=direction):
                    query = {} if (column, direction) == ('expires', 'ascending') else {'sort': column, 'dir': direction}
                    self.assertEqual({'rows': rows, 'aria': direction, 'wrote': 1, 'query': query}, got['columns'][column][turn])
        self.assertEqual({'rows': self.ORDER['expires'][0], 'query': {}}, got['backToDefault'])
        self.assertEqual({'rows': self.ORDER['name'][1], 'aria': 'descending', 'writes': 0}, got['reload'])

    def test_state_sorts_by_what_needs_the_reader_first(self):
        got = seen(self, 'stateRank')
        self.assertEqual(['not-awake', 'error', 'changes-requested', 'blocked', 'unknown', 'working', 'waiting-review', 'idle', 'disabled'],
                         got['order'])
        self.assertEqual([['not-computed', 'unknown'], ['waiting-integration', 'waiting-review'], ['unknown', 'not-computed'],
                          ['waiting-review', 'waiting-integration']], got['ties'])
        self.assertEqual(['feedback', 'idle'], got['flat'])

    def test_machine_sort_ignores_hidden_non_owned_machines(self):
        # Bravo's machine (a-box) is another account's: the row shows a dash, so it must not sort before Zulu's z-box.
        got = seen(self, 'machineSort')
        self.assertEqual(['zulu', 'alpha', 'bravo'], got['ascending'])
        self.assertEqual(['z-box', '—', '—'], got['shown'])
        self.assertEqual(['zulu', 'alpha', 'bravo'], got['descending'])
        self.assertFalse(got['leaked'])

    def test_the_query_is_only_what_a_reload_needs(self):
        got = seen(self, 'pure')
        self.assertEqual({}, got['bare'])
        self.assertEqual({}, got['blank'])
        self.assertEqual({'project': 'alpha', 'status': 'blocked', 'q': 'her', 'sort': 'name', 'dir': 'ascending', 'agent': 'agt_one'}, got['full'])
        self.assertEqual({'sort': 'expires', 'dir': 'descending'}, got['down'])
        default = {'column': 'expires', 'direction': 'ascending'}
        self.assertEqual([default, {'column': 'name', 'direction': 'descending'}, {'column': 'name', 'direction': 'ascending'}], got['sorts'][:3])
        self.assertEqual('expires', got['sorts'][3]['column'])          # a word every object has is no column
        self.assertEqual('ascending', got['sorts'][4]['direction'])


class ExpiryAndRole(unittest.TestCase):
    def test_urgent_expiry_flagged_crit_and_projects_role_shown_when_project_all(self):
        got = seen(self, 'expiry', 'expiryAndRoles')
        self.assertEqual({'id': 'agt_urgent', 'band': 'urgent', 'crit': True, 'warn': False, 'text': 'urgent'}, got['urgent'])
        # Its urgent key no longer works: only the working key's warning counts.
        self.assertEqual({'id': 'agt_warned', 'band': 'warning', 'crit': False, 'warn': True, 'text': 'soon'}, got['warned'])
        self.assertIsNone(got['calm'])
        roles = seen(self, 'roles', 'expiryAndRoles')
        self.assertIn('Alpha (coordinator)', roles['coordinator']['cell'])
        self.assertIn('Beta', roles['coordinator']['cell'])
        self.assertNotIn('Beta (coordinator)', roles['coordinator']['cell'])
        self.assertIsNone(roles['coordinator']['role'])
        self.assertEqual(('reviewer', 'worker'), (roles['reviewer']['role'], roles['worker']['role']))


class FiltersAndSearchInTheQuery(unittest.TestCase):
    def test_filters_and_search_url_round_trip_without_extra_reads(self):
        got = seen(self, 'filters')
        self.assertEqual(0, got['writesAtLoad'])
        query = {'sort': 'name', 'dir': 'ascending'}                    # a filter never wipes the sort
        for name, value, rows in (('project', 'alpha', ['hawk', 'heron', 'kite']), ('role', 'coordinator', ['hawk', 'heron']),
                                  ('online', 'online', ['hawk', 'heron']), ('kind', 'VS Code', ['hawk', 'heron']), ('status', 'blocked', ['hawk', 'heron'])):
            query = {**query, name: value}
            with self.subTest(filter=name):
                self.assertEqual({'rows': rows, 'wrote': 1, 'query': query}, got['each'][name])
        self.assertEqual({**query, 'q': 'her'}, got['typing']['query'])
        self.assertEqual({'rows': ['heron'], 'box': 'her', 'writes': 0}, got['reload'])
        self.assertEqual({'rows': ['kite'], 'query': {'owner': 'usr_cora'}}, got['owner'])
        self.assertEqual({'agents': 1, 'others': []}, got['reads'])

    def test_the_search_is_written_once_250_ms_after_the_last_key(self):
        got = seen(self, 'filters')
        self.assertEqual(['heron'], got['typing']['rows'])              # the rows never wait
        self.assertEqual((0, 0, 1, True), (got['typing']['wroteAtOnce'], got['typing']['wroteEarly'], got['typing']['wrote'], got['typing']['waitedEnough']))
        self.assertEqual(250, got['debounce'])
        self.assertEqual({'rows': 4, 'hasQ': False}, got['blank'])
        self.assertEqual(0, got['leftWrites'])

    def test_show_all_and_the_searchs_own_clear_write_at_once(self):
        got = seen(self, 'filters')
        self.assertEqual({'rows': ['hawk', 'heron', 'kite', 'lark'], 'wrote': 1, 'query': {'sort': 'name', 'dir': 'ascending'}, 'box': '', 'later': 1}, got['showAll'])
        self.assertEqual({'rows': ['hawk', 'heron', 'kite', 'lark'], 'wrote': 1, 'hasQ': False, 'box': ''}, got['clearSearch'])


class OneClickOneAgent(unittest.TestCase):
    OPEN = {'open': True, 'current': 'true', 'expanded': 'true'}
    SHUT = {'open': False, 'current': None, 'expanded': 'false'}

    def test_row_click_opens_panel_writes_agent_in_url_and_never_moves_table(self):
        got = seen(self, 'rowClick')
        self.assertEqual({'panels': ['agt_two'], 'mark': self.OPEN, 'wrote': 1, 'query': {'agent': 'agt_two'}, 'same': True, 'focus': 'close-panel'}, got['first'])
        self.assertEqual({'panels': ['agt_three'], 'mark': self.OPEN, 'before': self.SHUT, 'query': {'agent': 'agt_three'}, 'same': True}, got['second'])
        self.assertEqual({'panels': [], 'hasAgent': False, 'same': True, 'mark': self.SHUT}, got['again'])
        self.assertEqual([], got['checkbox'])                           # ticking a row is not opening it
        self.assertEqual([], got['whileSelecting'])                     # nor is copying text out of it
        self.assertEqual({'panels': ['agt_one'], 'query': {'agent': 'agt_one'}}, got['button'])

    def test_selection_restored_from_url_and_unknown_agent_is_silent(self):
        got = seen(self, 'selection')
        self.assertEqual({'panels': ['agt_two'], 'history': 1, 'writes': 0, 'panelFocused': False, 'mark': self.OPEN}, got['atLoad'])
        self.assertEqual({'panels': ['agt_two'], 'query': {'project': 'alpha', 'agent': 'agt_two'}}, got['filtered'])
        self.assertEqual({'panels': [], 'query': {'project': 'alpha'}}, got['closed'])
        self.assertEqual({'panels': [], 'rows': 3, 'named': False, 'alerts': 0, 'notFound': False, 'history': 0}, got['unknown'])
        self.assertEqual({'project': 'alpha'}, got['unknownThenFilter'])

    def test_a_panel_whose_row_a_filter_hides_stays_open_and_says_so(self):
        got = seen(self, 'hidden')
        note = {'hidden': False, 'text': 'Hidden by current filter'}
        self.assertEqual({'panels': ['agt_three'], 'note': note, 'query': {'project': 'alpha', 'agent': 'agt_three'}, 'samePanel': True, 'rows': ['one', 'two']}, got['filtered'])
        self.assertEqual({'note': {**note, 'hidden': True}, 'samePanel': True}, got['shown'])
        self.assertTrue(got['before']['hidden'])
        self.assertEqual({'panels': ['agt_three'], 'note': note}, got['searched'])
        self.assertEqual({'panels': [], 'focus': 'agents'}, got['closed'])

    def test_a_failed_read_keeps_the_open_agent_for_the_next_one(self):
        got = seen(self, 'failedRead')
        self.assertEqual(([], 0), (got['panels'], got['rows']))
        self.assertEqual({'wrote': 0, 'scrolled': 0}, got['escape'])    # no panel is shown, so Escape has nothing to close
        self.assertEqual({'panels': ['agt_two'], 'query': {'agent': 'agt_two'}}, got['again'])


class ASecretOnItsWay(unittest.TestCase):
    def test_closing_sorting_or_filtering_never_loses_a_new_secret(self):
        # The page writes its own query while the request is out. Only leaving the page may withhold the secret.
        got = seen(self, 'secret')
        for name in ('close', 'sort', 'filter'):
            with self.subTest(change=name):
                self.assertEqual({'posted': 1, 'issued': True, 'left': False}, got[name])
        self.assertEqual({'posted': 1, 'issued': False, 'left': True}, got['leave'])


class TheKeyboard(unittest.TestCase):
    def test_escape_from_table_and_modal_dialog_guard(self):
        got = seen(self, 'escape')
        self.assertEqual({'panels': [], 'hasAgent': False, 'scroll': [0, 640], 'focus': 'agt_two'}, got['fromTheTable'])
        self.assertEqual({'panels': [], 'wrote': 0}, got['nothingOpen'])
        self.assertEqual((1, ['agt_two']), (got['confirmOpen'], got['underConfirm']))
        self.assertEqual(['agt_two'], got['underAttributeDialog'])
        self.assertEqual([], got['afterDialogs'])
        # One listener however often the page is drawn; a page already left takes its own away and closes nothing.
        self.assertEqual(1, got['listeners'])
        self.assertEqual({'panels': ['agt_two'], 'listeners': 0}, got['afterLeaving'])

    def test_keyboard_navigation_rows_without_fetching_history(self):
        got = seen(self, 'keyboard')
        self.assertEqual([['ArrowDown', 1], ['End', 2], ['ArrowDown', 2], ['Home', 0], ['ArrowUp', 0]], got['steps'])
        self.assertEqual([True] * 5, got['prevented'])                  # the page does not scroll under the moving focus
        self.assertEqual(0, got['withCtrl'])
        self.assertTrue(got['fromCheckbox'])
        self.assertEqual({'history': 0, 'panels': 0, 'writes': 0}, got['moving'])
        self.assertEqual({'panels': [1], 'history': 1}, got['opened'])
        self.assertEqual([1, 2, 0, 1, 0, 2, None, None], got['rowTarget'])


class ThePanel(unittest.TestCase):
    def test_panel_contents_claims_resume_credentials_notes_and_folder(self):
        got = seen(self, 'panel')
        claims = got['claims']
        self.assertIsNotNone(claims, 'the panel has no Work & claims block')
        self.assertEqual('SECTION', claims['tag'])
        self.assertEqual({'claimed': '2', 'in_progress': '1', 'awaiting_review': '3', 'claimable': '4'}, dict(claims['counts']))
        self.assertEqual((0, 1), (claims['none'], claims['truncated']))
        self.assertIn('3', claims['limit'])
        self.assertFalse(claims['leaks'], 'a task id or title is in the claims block (Q2)')
        own = got['own']
        self.assertEqual([True] * 5, [own[k] for k in ('resume', 'revoke', 'issue', 'oldKeys', 'folderField')])
        self.assertEqual((1, 1, '/srv/agents/full'), (own['extend'], own['folderRow'], own['folder']))
        self.assertIn('desk-one', own['notes'])
        self.assertIn('wake by ping', own['notes'])
        self.assertEqual((True, True), (own['machineField'], own['notesField']))
        # Another account's agent, for a superuser: everything but machine and notes.
        other = got['superuserOther']
        self.assertEqual((None, False, False, True, 1), (other['notes'], other['machineField'], other['notesField'], other['folderField'], other['folderRow']))
        self.assertFalse(got['superuserSees'])
        # A folder the server hides is not "Not recorded", and there is no form for it.
        hidden = got['hiddenFolder']
        self.assertEqual((0, False, None, 0), (hidden['folderRow'], hidden['folderField'], hidden['folder'], hidden['extend']))

    def test_claims_say_none_and_say_when_the_read_was_cut_short(self):
        got = seen(self, 'panel')
        for name, none, truncated in (('idle', 1, 0), ('snapshotTruncated', 0, 1), ('truncatedInCounts', 0, 0)):
            with self.subTest(case=name):
                self.assertIsNotNone(got[name], 'the panel has no Work & claims block')
                self.assertEqual((none, truncated), (got[name]['none'], got[name]['truncated']))

    def test_what_it_may_do_opens_by_itself_when_a_key_expires_soon(self):
        got = seen(self, 'panel')
        self.assertEqual((True, False), (got['oneKeySoon']['scopesOpen'], got['oneKeyCalm']['scopesOpen']))


class TheTableItself(unittest.TestCase):
    def test_a_redraw_keeps_the_scroll_of_the_table(self):
        self.assertEqual({'top': 420, 'tableWrap': True}, seen(self, 'scrollKept'))

    def test_the_head_is_sticky(self):
        css = re.sub(r'/\*.*?\*/', '', (WEB.parent / 'css' / 'app.css').read_text(encoding='utf-8'), flags=re.S)
        rules = [body for selector, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css) if re.search(r'\.agent-table\s+(thead\s+)?th\b', selector)]
        self.assertTrue(any(re.search(r'position:\s*sticky', body) and re.search(r'\btop:\s*0', body) for body in rules), rules)


class CharacterisationWhoMayDoWhat(unittest.TestCase):
    """Every action of the page, and who is offered it: the values are what 54b3f6e0 offers, and slice 1 changes none.

    One agent, owned by Olive, working in Alpha. The page is given what the service answers each viewer: their own
    agents, or every agent for a superuser. So the last three viewers have no row for Olive's agent at all; Alpha's
    owner sees it in the read-only list of other people's agents."""
    VIEWERS = ('owner', 'superuser_own', 'superuser_other', 'project_owner', 'coordinator', 'member')
    ACCESS = {
        #                                     owner  su own su other  p.owner coord. member
        'row in the table':                  (True,  True,  True,     False, False, False),
        'tick for a bulk action':            (True,  True,  True,     False, False, False),
        'extend selected':                   (True,  True,  True,     False, False, False),
        'extend all expiring':               (True,  True,  True,     False, False, False),
        'copy the account and agent IDs':    (True,  True,  True,     False, False, False),
        'copy the resume prompt':            (True,  True,  True,     False, False, False),
        'see and copy the folder':           (True,  True,  True,     False, False, False),
        'see machine and notes':             (True,  True,  False,    False, False, False),
        'set up folder':                     (True,  True,  True,     False, False, False),
        'revoke old keys':                   (True,  True,  True,     False, False, False),
        'change claim limit':                (True,  True,  True,     False, False, False),
        'change folder':                     (True,  True,  True,     False, False, False),
        'change machine':                    (True,  True,  False,    False, False, False),
        'change notes':                      (True,  True,  False,    False, False, False),
        'change projects':                   (True,  True,  True,     False, False, False),
        'extend one key':                    (True,  True,  True,     False, False, False),
        'revoke one key':                    (True,  True,  True,     False, False, False),
        'narrow scopes and issue a secret':  (True,  True,  True,     False, False, False),
        'widen scopes':                      (True,  True,  False,    False, False, False),
        'confirm inferred scopes':           (True,  True,  False,    False, False, False),
        'disable':                           (True,  True,  False,    False, False, False),
        'enable':                            (True,  True,  False,    False, False, False),
        'check open claims':                 (True,  True,  False,    False, False, False),
        'release claims':                    (True,  True,  False,    False, False, False),
        'keep claims':                       (True,  True,  False,    False, False, False),
        'history':                           (True,  True,  True,     False, False, False),
        'add to a project':                  (True,  True,  False,    False, False, False),
        'told whom to ask to add it':        (False, False, True,     False, False, False),
        'read-only row under other people':  (False, False, False,    True,  False, False),
    }
    PAGE = {
        'add an agent':                              (True,  True,  True,  True,  True,  True),
        'choose the owner of a new agent':           (False, True,  True,  False, False, False),
        'audit inferred or unknown scopes':          (False, True,  True,  False, False, False),
        'mine, all or one owner':                    (False, True,  True,  False, False, False),
        'filter by project, online, tool and status': (True, True,  True,  True,  True,  True),
        'role here, with one project':               (True,  True,  True,  True,  True,  True),
        'search':                                    (True,  True,  True,  True,  True,  True),
        "read the project's own agents list":        (False, True,  True,  True,  False, False),
    }

    def test_every_action_still_available_with_unchanged_gates(self):
        got = seen(self, 'access')
        self.assertEqual(set(self.VIEWERS), set(got))
        for part, table in (('agent', self.ACCESS), ('page', self.PAGE)):
            for viewer in self.VIEWERS:                                 # nothing measured that the table does not list
                self.assertEqual(set(table), set(got[viewer][part]))
            for action, who in table.items():
                with self.subTest(action=action):
                    self.assertEqual(dict(zip(self.VIEWERS, who)), {viewer: got[viewer][part][action] for viewer in self.VIEWERS})


class CharacterisationOfTheBase(unittest.TestCase):
    def test_scale_30_and_100_agents_single_batched_read(self):
        got = seen(self, 'scale')
        for count in (30, 100):
            with self.subTest(agents=count):
                one = got[str(count)]
                self.assertEqual(1, len(one['queries']), one['queries'])
                self.assertEqual(('100', 'false'), (one['queries'][0].get('limit'), one['queries'][0].get('unconfirmed')))
                self.assertFalse(one['queries'][0].get('cursor'))
                # Sort, filter and search over the loaded rows: Agent 010 to 019, the odd ones, and no request.
                self.assertEqual((count, 0, 5, 0), (one['rows'], one['perAgent'], one['narrowed'], one['more']))

    def test_the_not_awake_notice_and_the_score_line_stay(self):
        # kittrial-5bb.637 and .650.4, slice 2: the row's state and score, and the panel's banner.
        got = seen(self, 'kept')
        self.assertEqual('Not awake', got['state'])
        self.assertIn('Not awake: no wake lane (since ', got['banner'] or '')
        score = {'hidden': False, 'text': 'Score (30d): rounds avg 1.5 · 3 approved · honest 5/6 · 2 own-move stalls'}
        self.assertEqual((score, score, 1), (got['score'], got['scoreAfterSort'], got['scoreReads']))
        self.assertTrue(got['unscored']['hidden'])

    def test_role_here_in_one_project_reads_as_before(self):
        got = seen(self, 'rolesInOneProject', 'expiryAndRoles')
        self.assertIn('coordinator here', got['coordinator'])
        self.assertIn('member here', got['member'])
        self.assertEqual(0, got['generic'])

    def test_a_bad_sort_reads_as_the_default(self):
        self.assertEqual({'rows': SortingInTheQuery.ORDER['expires'][0], 'aria': 'ascending'}, seen(self, 'sorting')['invalid'])

    def test_the_filter_keys_are_as_before_and_none_travels_with_a_project_switch(self):
        got = seen(self, 'filters')
        self.assertEqual(['project', 'owner', 'role', 'online', 'notin'], got['keys'])
        self.assertTrue(got['switchKeys'])
        self.assertFalse(set(got['keys']) & set(got['switchKeys']))


if __name__ == '__main__':
    unittest.main()
