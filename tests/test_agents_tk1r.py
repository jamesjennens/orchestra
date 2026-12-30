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
