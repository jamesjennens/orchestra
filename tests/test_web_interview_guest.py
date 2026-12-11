"""Guest page through the application entry point, with the browser DOM shim."""
import shutil
import subprocess
import unittest
from pathlib import Path


TESTS = Path(__file__).resolve().parent


class InterviewGuestPageTests(unittest.TestCase):
    def run_page(self, scenario):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        app = TESTS.parent / 'web' / 'js' / 'app.js'
        done = subprocess.run([node, str(TESTS / 'web_interview_guest.mjs'),
                               (TESTS / 'web_dom_shim.mjs').as_uri(), app.as_uri(), scenario],
                              capture_output=True, text=True, timeout=45)
        self.assertEqual(0, done.returncode, done.stderr)

    def test_g16_the_guest_binds_once_and_can_return_by_bookmark_or_original_link(self):
        self.run_page('resume')

    def test_g17_d1_forgetting_the_browser_clears_the_tab_draft(self):
        self.run_page('forget')

    def test_g7_d1_ending_or_suspending_the_session_clears_the_tab_draft(self):
        for code in ('interview_closed', 'interview_links_disabled', 'guest_session_expired'):
            with self.subTest(code=code):
                self.run_page(code)

    def test_g19_guest_start_does_not_call_member_current_or_retry_a_refusal(self):
        self.run_page('unknown')

    def test_g12_the_inviter_can_confirm_after_the_guest_finished(self):
        self.run_page('member-finished-binding')

    def test_f_should4_inviter_page_shows_not_ready_prerequisite_banner(self):
        self.run_page('member-not-ready')


if __name__ == '__main__':
    unittest.main()
