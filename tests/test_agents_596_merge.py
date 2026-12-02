"""kittrial-5bb.596 r2 + .522 s3: the merge's resolution of list() (web/js/views/agents.js), pinned.

The plain merge throws (loaded.owners removed by .596, still read by s3's Owner select). The resolution keeps
.596's multiple_owners and its single agents request, and builds loaded.owners only from the rows already read.
Here a superuser with two owners sees the other owner named in the Owner select, after exactly one agents request.
KITTRIAL_596M_WEB, when set, names another tree's web/js (mutants).
"""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_596M_WEB') or TESTS.parent / 'web' / 'js')


class MergeResolution(unittest.TestCase):
    def test_the_owner_select_names_the_other_owner_after_one_agents_request(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_agents_596_merge.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri()],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        out = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertNotIn('error', out, out.get('error'))
        self.assertEqual(['One owner…', 'Cora Lee'], out['ownerOptions'])
        self.assertEqual(1, out['agentReads'])


if __name__ == '__main__':
    unittest.main()
