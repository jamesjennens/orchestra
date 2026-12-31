"""Agents sign-in guidance, with real web modules and a synthetic roster."""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

import http_authority

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_TK1R_WEB') or TESTS.parent / 'web' / 'js')


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class SignIns(unittest.TestCase):
    def check_case(self, name):
        scopes = dict(fenced=sorted(http_authority.FENCED_SCOPES),
                      ordinary=sorted(set(http_authority.CREDENTIAL_SCOPES) - http_authority.FENCED_SCOPES))
        result = subprocess.run(['node', str(TESTS / 'web_agents_tk1r.mjs'), WEB.as_uri() + '/',
                                 name, json.dumps(scopes)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr[-2500:])

    def test_scope_parity(self):
        self.check_case('parity')

    def test_both_modes(self):
        self.check_case('targets')

    def test_activity_window(self):
        self.check_case('activity')

    def test_summary_counts(self):
        self.check_case('counts')

    def test_summary_and_filters(self):
        self.check_case('summary')

    def test_zero_and_legacy(self):
        self.check_case('quiet')

    def test_owners_and_text(self):
        self.check_case('owners')

    def test_tick_and_confirm(self):
        self.check_case('tick')

    def test_success_before_reread(self):
        self.check_case('pending')

    def test_replacement(self):
        self.check_case('replace')

    def test_status_in_both_lists(self):
        self.check_case('status')

    def test_ended_and_revoked(self):
        self.check_case('ended')

    def test_row_date(self):
        self.check_case('row')

    def test_expiry_order(self):
        self.check_case('expiryOrder')

    def test_uncertain(self):
        self.check_case('uncertain')

    def test_suspended(self):
        self.check_case('suspended')

    def test_overflow(self):
        self.check_case('overflow')

    def test_bad_scopes(self):
        self.check_case('badScopes')

    def test_retry(self):
        self.check_case('retry')

    def test_session(self):
        self.check_case('session')

    def test_single_failure(self):
        self.check_case('singleFailure')

    def test_single_pending(self):
        self.check_case('singlePending')

    def test_unmanaged(self):
        self.check_case('unmanaged')

    def test_advice(self):
        self.check_case('advice')

    def test_revoke_warnings(self):
        self.check_case('revokeWarnings')

    def test_urgency(self):
        self.check_case('urgency')

    def test_dates(self):
        self.check_case('dates')

    def test_skew(self):
        self.check_case('skew')

    def test_unanswered(self):
        self.check_case('unanswered')

    def test_focus(self):
        self.check_case('focus')

    def test_missing_owners(self):
        self.check_case('missingOwners')

    def test_hidden(self):
        self.check_case('hidden')

    def test_disabled(self):
        self.check_case('disabled')

    def test_future_end(self):
        self.check_case('futureEnd')

    def test_just_extended(self):
        self.check_case('justExtended')

    def test_busy_hint(self):
        self.check_case('busyHint')

    def test_outcomes(self):
        self.check_case('outcomes')

    def test_revoke_offline(self):
        self.check_case('revokeOffline')

    def test_change_read(self):
        self.check_case('changeRead')

    def test_next_batch(self):
        self.check_case('nextBatch')

    def test_lost_read(self):
        self.check_case('lostRead')

    def test_retry_twice(self):
        self.check_case('retryTwice')

    def test_retry_search(self):
        self.check_case('retrySearch')

    def test_single_revoke(self):
        self.check_case('singleRevoke')

    def test_urgent_groups(self):
        self.check_case('urgentGroups')

    def test_blocked_tone(self):
        self.check_case('blockedTone')

    def test_mixed_card(self):
        self.check_case('mixedCard')

    def test_panel_busy(self):
        self.check_case('panelBusy')

    def test_panel_during_batch(self):
        self.check_case('panelDuringBatch')

    def test_revoke_busy(self):
        self.check_case('revokeBusy')

    def test_single_date(self):
        self.check_case('singleDate')

    def test_single_history(self):
        self.check_case('singleHistory')

    def test_due_now(self):
        self.check_case('dueNow')

    def test_filter_focus(self):
        self.check_case('filterFocus')

    def test_same_name(self):
        self.check_case('sameName')

    def test_panel_outcomes(self):
        self.check_case('panelOutcomes')

    def test_revoke_during_batch(self):
        self.check_case('revokeDuringBatch')

    def test_old_keys_during_batch(self):
        self.check_case('oldKeysDuringBatch')

    def test_selected_during_change(self):
        self.check_case('selectedDuringChange')

    def test_just_extended_speaks(self):
        self.check_case('justExtendedSpeaks')

    def test_revoke_focus(self):
        self.check_case('revokeFocus')

    def test_grey_revoke(self):
        self.check_case('greyRevoke')

    def test_grey_old_keys(self):
        self.check_case('greyOldKeys')

    def test_own_words(self):
        self.check_case('ownWords')
