"""kittrial-5bb.630: the Agents table's actions under Node (tests/web_agents_table_630.mjs, tests/web_dom_shim.mjs).

Plan 01a232f2, VERIFIED 2026-12-02 05:10Z with conditions C1-C9. Every request goes through the existing routes, one
key at a time, and each carries its own Idempotency-Key (web/js/api.js mutate).
- Extend selected: every working key of the ticked rows; a refusal is reported and the rest still run; the list is
  read again after. A superuser's confirm names every owner affected (C2).
- Extend all expiring: offered only when GET /v1/agents says extend_all_expiring (C4); only expires_soon keys.
- Revoke old keys: a fresh read of the agent first; the ticked set of that read only, dead keys first (C2); an in-use
  older key is listed unticked; a key that became the newest working key is never sent; a 404 is a key already gone
  (C2); an older [nudges] key beside a newer work key is not old (C1).
- A member: the two-account note; no tick and no revoke on a row it does not own.
- Search: name, owner, and machine only on rows that show the machine (C8).
- The count line names what hides rows, with a one-click clear.
- Details are built on open; history is read when the details open and kept (not read again on reopen); a row that
  opened by itself can be closed.
KITTRIAL_630_WEB, when set, names another tree's web/js (failing first on the base, mutants).
"""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_630_WEB') or TESTS.parent / 'web' / 'js')
_RESULT = None


def seen(case, key):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_agents_table_630.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri()],
                              capture_output=True, text=True, timeout=300)
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    for name, error in _RESULT.get('errors', {}).items():
        if key.startswith(name):
            case.fail('section %s failed: %s' % (name, error))
    return _RESULT.get(key)


class BulkExtend(unittest.TestCase):
    def test_extend_all_expiring_is_offered_only_when_the_installation_says_so(self):
        got = seen(self, 'setting')
        self.assertEqual((0, 1, 0, 1), (got['off'], got['on'], got['unknown'], got['selectedOffered']))
        self.assertEqual((1, 0, 0), (got['offNotice'], got['onNotice'], got['unknownNotice']))
        self.assertEqual('Extend all expiring (2)', got['onLabel'])

    def test_policy_notices_link_to_the_settings_for_superusers_even_with_no_agents(self):
        got = seen(self, 'policyNotes')
        link = '#/admin/users?section=agent-credential-policy'
        self.assertEqual({'warningLink': link, 'extendLink': link, 'memberNotices': 0}, got)

    def test_extend_selected_sends_each_working_key_once_with_its_own_key_and_goes_on_after_a_refusal(self):
        got = seen(self, 'extendSelected')
        self.assertEqual(['c1', 'k1', 'k2'], got['paths'])          # k3 is dead: not sent
        self.assertEqual(3, len(set(got['keys'])))
        self.assertTrue(all(got['keys']))
        self.assertEqual('2 extended, 1 refused', got['report'])
        self.assertEqual([['c1', 'done'], ['k1', 'done'], ['k2', 'refused']], got['states'])
        self.assertEqual(2, got['reread'])                         # the load, and the read after the batch
        self.assertIn('Owners: Cora Lee, Admin', got['asked'])

    def test_extend_all_expiring_takes_only_the_expiring_keys_and_cancel_sends_nothing(self):
        got = seen(self, 'extendAll')
        self.assertEqual(['/v1/agents/agt_kite/credentials/c1/extend', '/v1/agents/agt_heron/credentials/k1/extend'], got['paths'])
        self.assertEqual(0, seen(self, 'extendAllCancel'))


class RevokeOldKeys(unittest.TestCase):
    def test_the_old_keys_are_listed_with_the_in_use_key_unticked(self):
        self.assertEqual([['k2', 'b', False, True], ['k3', 'a', True, False]], seen(self, 'oldKeys'))
        self.assertEqual('2 old keys', seen(self, 'oldKeysSummary'))

    def test_every_time_in_an_old_key_line_is_a_time_element(self):
        # Neon SHOULD-1 (r1 review): 'expires [object HTMLTimeElement]' and 'in use (last used [object ...])'.
        # k2 (in use, older working): created, last used, expires, and last used again in the in-use chip = 4.
        # k3 (dead): created and expires-or-no-longer-works: created only, plus 'no longer works' = 1.
        self.assertEqual([['k2', False, 4], ['k3', False, 1]], seen(self, 'oldKeysTimes'))

    def test_a_fresh_read_comes_first_and_only_the_ticked_keys_are_revoked(self):
        got = seen(self, 'revokeDefault')
        self.assertEqual(('GET /v1/agents/agt_heron', 1, ['k3']), (got['firstCall'], got['fresh'], got['revoked']))
        self.assertIn('Owner: Admin', got['asked'])

    def test_dead_keys_go_first_each_with_its_own_key(self):
        got = seen(self, 'revokeBoth')
        self.assertEqual(['k3', 'k2'], got['revoked'])
        self.assertEqual(2, len(set(got['keys'])))
        self.assertIn('IN USE', got['asked'])

    def test_a_refresh_never_widens_the_set(self):
        # codexrev M2: r2 (ticked by default as unused) was used since the panel opened, and r4 is a new older key.
        # The confirmed set is what the reader saw ticked, minus a key now in use without an explicit tick: only r3.
        self.assertEqual([['r2', True], ['r3', True]], seen(self, 'noWidenShown'))
        self.assertEqual({'revoked': ['r3'], 'askedR2': False, 'askedR4': False}, seen(self, 'noWiden'))

    def test_the_older_working_key_is_revoked_naming_the_key_it_keeps(self):
        # codexrev M4: k2 (older working) names k1, the newest working key of its scopes; k3 (dead) names none.
        self.assertEqual([{}, {'keep': 'k1'}], seen(self, 'revokeBoth')['bodies'])

    def test_a_batch_drops_the_cached_history_of_the_agents_it_changed(self):
        # codexrev S2: reopening the agent after its old keys were revoked reads its history again.
        self.assertEqual({'before': 1, 'after': 2}, seen(self, 'historyAfterBatch'))

    def test_a_404_is_a_key_already_gone(self):
        self.assertEqual('0 revoked, 1 already gone, 0 refused', seen(self, 'revoke404'))

    def test_a_key_that_became_the_newest_is_never_sent(self):
        self.assertEqual(['k3'], seen(self, 'revokeNewestKept')['revoked'])

    def test_an_older_nudges_key_beside_a_newer_work_key_is_not_old(self):
        self.assertEqual(0, seen(self, 'larkOldKeys'))


class SameNamedOwners(unittest.TestCase):
    def test_the_confirmation_names_each_owner_once_by_id_and_tells_same_names_apart(self):
        # codexrev S3: two owners called Sam (three agents) are two owners, shown with their ids.
        asked = seen(self, 'sameNamedOwners') or ''
        self.assertIn('Owners: Sam (usr_sam_a), Sam (usr_sam_b)', asked)


class WhoSeesWhat(unittest.TestCase):
    def test_a_member_gets_the_note_and_no_action_on_a_row_it_does_not_own(self):
        got = seen(self, 'member')
        self.assertIn('Only agents owned by Alex are listed.', got['note'])
        self.assertEqual(['agt_wren'], got['ticks'])
        self.assertEqual((1, ['m0']), (got['revokeButtons'], got['oldKeyTicks']))
        self.assertEqual(0, seen(self, 'superuserNote'))

    def test_search_matches_the_machine_only_where_the_row_shows_it(self):
        got = seen(self, 'search')
        self.assertEqual(['agt_heron'], got['own'])
        self.assertEqual([], got['others'])
        self.assertEqual(['agt_kite'], got['owner'])
        self.assertEqual(['agt_heron', 'agt_kite', 'agt_lark'], got['none'])

    def test_the_count_line_names_what_hides_rows_and_clears_it(self):
        got = seen(self, 'hidden')
        self.assertEqual('2 of 3 agents shown', got['count'])
        self.assertEqual(['· 1 hidden by the Owner filter (Mine) ·'], got['reasons'])
        self.assertEqual((1, ['agt_heron', 'agt_lark']), (got['bottom'], got['rows']))
        self.assertEqual({'rows': ['agt_heron', 'agt_kite', 'agt_lark'], 'count': '3 agents'}, seen(self, 'hiddenCleared'))


class LatestLoad(unittest.TestCase):
    def test_a_slow_earlier_answer_never_replaces_the_latest(self):
        # codexrev M3: the audit box on (a slow filtered read) then off (a full read): the full roster stays.
        self.assertEqual({'rows': ['agt_heron', 'agt_kite', 'agt_lark'], 'auditNote': 0, 'busy': None}, seen(self, 'latestLoad'))


class TheSidePanel(unittest.TestCase):
    """J2 (James, 2026-12-02): details never push the list down. They open in one side panel; the table keeps its place
    (the same table element, no row added); closing returns the scroll and the focus. Nothing opens by itself: a row
    that needs attention is marked (coordinator 23:34Z, Q2). History is read when the reader opens an agent, once."""

    def test_nothing_opens_at_load_and_the_attention_row_is_marked(self):
        got = seen(self, 'lazy')
        self.assertEqual(([], 0, ['agt_heron'], 0), (got['panelsAtLoad'], got['historyAtLoad'], got['marked'], got['detailsRows']))

    def test_opening_adds_no_row_and_keeps_the_table(self):
        got = seen(self, 'lazy')['afterOpen']
        self.assertEqual((['agt_rook'], 1, 'true', True, 0), (got['panels'], got['history'], got['expanded'], got['sameTable'], got['rowsAdded']))
        self.assertEqual('close-panel', got['focus'])
        self.assertEqual(['Machine: — · Keys: 1'], got['machineKeys'])

    def test_one_panel_another_agent_replaces_it(self):
        got = seen(self, 'lazy')['another']
        self.assertEqual((['agt_heron'], 2, 'false', 'true', True),
                         (got['panels'], got['history'], got['rookExpanded'], got['heronExpanded'], got['sameTable']))

    def test_escape_closes_and_returns_the_scroll_and_the_focus(self):
        got = seen(self, 'lazy')['afterEsc']
        self.assertEqual(([], [0, 640], 'false', 'agt_heron', True), (got['panels'], got['scroll'], got['expanded'], got['focus'], got['sameTable']))

    def test_history_is_kept_on_reopen_and_close_closes(self):
        got = seen(self, 'lazy')
        self.assertEqual({'panels': ['agt_rook'], 'history': 2}, got['afterReopen'])
        self.assertEqual({'panels': [], 'rows': 0}, got['afterClose'])
        self.assertEqual(0, seen(self, 'nulls'))


class FindAnAgent(unittest.TestCase):
    """J3 (James, 2026-12-02: "I have to scroll all over to find an agent"): Runs in (the agent's tool field, as the
    cards show it, 'Agent' when absent) and Status (the attention state, plus Disabled) beside Project, Owner, Online
    and the search, applied in the browser over the whole loaded list; in the query so a reload keeps them."""

    def test_runs_in_and_status_offer_what_the_loaded_agents_have(self):
        got = seen(self, 'find')
        self.assertEqual(['Any', 'Agent', 'Claude Code', 'VS Code'], got['kinds'])
        self.assertEqual(['Any', 'Has feedback to act on', 'Could take more work', 'Working', 'Blocked', 'Disabled'], got['statuses'])

    def test_the_state_cell_names_the_server_state_as_the_cards_do(self):
        # changes-requested is 'Has feedback to act on' (attentionOf), not the raw server word.
        self.assertEqual('Has feedback to act on', seen(self, 'find')['kiteChip'])

    def test_each_filter_narrows_alone_and_together_and_is_written(self):
        got = seen(self, 'find')
        self.assertEqual(['agt_heron', 'agt_wren'], got['kind']['rows'])
        self.assertEqual({'kind': 'VS Code'}, got['kind']['query'])
        self.assertIn('the Runs in filter (VS Code)', got['kind']['reasons'])
        self.assertEqual({'rows': ['agt_heron'], 'query': {'kind': 'VS Code', 'status': 'blocked'}}, got['both'])
        self.assertEqual(['agt_kite'], got['feedback'])
        self.assertEqual(['agt_lark'], got['disabled'])

    def test_show_all_clears_them_a_reload_keeps_them_and_nothing_is_read_again(self):
        got = seen(self, 'find')
        self.assertEqual({'rows': ['agt_heron', 'agt_kite', 'agt_lark', 'agt_wren'], 'query': {}}, got['cleared'])
        self.assertEqual(1, got['reads'])
        self.assertEqual(['agt_heron'], got['reload'])
        self.assertEqual(0, got['noneMatch'])

if __name__ == '__main__':
    unittest.main()
