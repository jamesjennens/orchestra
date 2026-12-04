"""kittrial-5bb.592 r5 (PM e): the Agents page shows complete:false visibly.

When some project on the page was read the slow way (the work path, after the direct read could not vouch for it), the
server answers complete:false and the page shows a status notice above the agents; with complete:true, or no field (an
older server), it shows none. The agents are shown either way.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = TESTS.parent / 'web' / 'js'


class IncompleteNotice(unittest.TestCase):
    def page(self, complete):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_agents_592_incomplete.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri(), complete],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        out = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertNotIn('error', out, out.get('error'))
        self.assertGreater(out['cards'], 0)            # the agents are shown either way (Mine filter: 2 of 3)
        return out['notices']

    def test_complete_false_shows_a_status_notice(self):
        notices = self.page('false')
        self.assertEqual(1, len(notices))
        self.assertEqual('status', notices[0]['role'])
        self.assertFalse(notices[0]['hidden'])
        self.assertIn('slower', notices[0]['text'])

    def test_complete_true_or_absent_shows_none(self):
        self.assertEqual([], self.page('true'))
        self.assertEqual([], self.page('absent'))


if __name__ == '__main__':
    unittest.main()
