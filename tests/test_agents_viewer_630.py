"""kittrial-5bb.630 J5: the Agents page never prints 'null' or 'undefined', whoever is signed in.

The office install showed 'null null' at the top left of a member's Agents page, the home install one 'null' for a
superuser. Cause, reproduced on main 4e3e4c79 under Node (tests/web_agents_viewer_630.mjs starts the whole app at
#/agents): web/js/views/agents.js passed null to host.replaceChildren for the absent Mine/All choice and the absent
audit note, and a browser inserts a null argument as the text "null". A member has neither, so two; a superuser has
the choice, so one. .522 s3 f90e228e removed the nulls; this pins it for the whole app and for a viewer whose display
fields are missing (an office account: no display name, no username), and the header's who box falls back to a label
instead of a lone '@' or '?'. KITTRIAL_630_WEB names another tree's web/js (failing first on the base).
"""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_630_WEB') or TESTS.parent / 'web' / 'js')
VIEWERS = {
    'member, every field': {'user': {'id': 'usr_paul', 'superuser': False, 'display_name': 'Paul Grey', 'username': 'paul'}},
    'member, no display fields': {'user': {'id': 'usr_paul', 'superuser': False}},
    'member, display fields null': {'user': {'id': 'usr_paul', 'superuser': False, 'display_name': None, 'username': None, 'role': None}},
    'superuser, every field': {'user': {'id': 'usr_james', 'superuser': True, 'display_name': 'James', 'username': 'james'}},
    'superuser, no display fields': {'user': {'id': 'usr_james', 'superuser': True}},
}
_SEEN = {}


def seen(case, viewer):
    if viewer not in _SEEN:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        shape = dict(VIEWERS[viewer], csrf_token='t')
        done = subprocess.run([node, str(TESTS / 'web_agents_viewer_630.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (WEB / 'app.js').as_uri(), json.dumps(shape)], capture_output=True, text=True, timeout=120)
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _SEEN[viewer] = json.loads(done.stdout.strip().splitlines()[-1])
    return _SEEN[viewer]


class NoNullForAnyViewer(unittest.TestCase):
    def test_the_agents_page_prints_no_null_or_undefined(self):
        for viewer in VIEWERS:
            with self.subTest(viewer=viewer):
                got = seen(self, viewer)
                self.assertTrue(got['agentsRead'])
                self.assertEqual([], got['hits'])
                self.assertEqual([], got['attrs'])

    def test_the_who_box_names_the_viewer_or_says_signed_in(self):
        self.assertEqual(['PG', 'Paul Grey', '@paul'], seen(self, 'member, every field')['who'])
        self.assertEqual(['J', 'James', 'Superuser'], seen(self, 'superuser, every field')['who'])
        for viewer in ('member, no display fields', 'member, display fields null'):
            with self.subTest(viewer=viewer):
                # No lone '?' avatar and no bare '@': the box says who in words it has.
                self.assertEqual(['Signed in'], seen(self, viewer)['who'])
        self.assertEqual(['Signed in', 'Superuser'], seen(self, 'superuser, no display fields')['who'])


if __name__ == '__main__':
    unittest.main()
