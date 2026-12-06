"""kittrial-5bb.618 slice 4: refusals and warnings readable on a phone (task item 5; coordinator C5).

Every printed line is at most 72 characters. A finding that would be longer elides its KEY in the middle at segment
boundaries ('.' and '-'), never mid-token, and prints the full key on the following lines, wrapped at those same
boundaries. Text too long even then wraps at spaces. A single key segment longer than the line is never cut: it
stands whole on its own line (the register's KEY does not bound a segment; such a key is the one exception).
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tools')]
import interfaces_manifest as manifest  # noqa: E402

WIDTH = 72
LONG = 'iface.refdata-office-corporate-actions-and-dividend-schedules.historical-archive.v12'


def tokens(key):
    return [t for t in re.split(r'[.-]', key) if t]


class PhoneText(unittest.TestCase):
    def test_a_short_finding_is_printed_as_it_is(self):
        self.assertEqual(['REFUSED iface.enquiry.v2: box has v1'], manifest.phone('REFUSED iface.enquiry.v2: box has v1'))

    def test_a_long_key_is_elided_at_a_boundary_and_given_whole_below(self):
        line = 'REFUSED %s: im2 needs it; this drops it' % LONG
        printed = manifest.phone(line)
        self.assertGreater(len(printed), 1)
        self.assertTrue(all(len(p) <= WIDTH for p in printed), printed)
        first = printed[0]
        self.assertTrue(first.startswith('REFUSED iface.'), first)
        self.assertIn('...', first)
        self.assertIn('.v12: im2 needs it; this drops it', first)
        # never cut mid-token: every token shown on the first line is a whole token of the key
        shown = first[len('REFUSED '):first.index(':')].replace('...', '.')
        self.assertTrue(set(tokens(shown)) <= set(tokens(LONG)), shown)
        # the full key, given back whole from the continuation lines
        rest = ''.join(p.strip() for p in printed[1:]).replace('key:', '', 1).strip()
        self.assertEqual(LONG, rest)

    def test_no_printed_line_ends_with_a_space(self):
        # r2 (Neon SHOULD 2): a line that is not a finding wrapped with a trailing space (73 characters).
        for line in ('x' * 30 + ' ' + 'y' * 30 + ' ' + 'z' * 30, 'Interfaces: ' + 'word ' * 20):
            with self.subTest(line=line[:30]):
                printed = manifest.phone(line)
                self.assertTrue(all(p == p.rstrip() and len(p) <= WIDTH for p in printed), printed)

    def test_long_text_wraps_at_spaces(self):
        line = 'WARNING iface.thing.v1: ' + ' '.join(['component-name-%d' % n for n in range(8)])
        printed = manifest.phone(line)
        self.assertTrue(all(len(p) <= WIDTH for p in printed), printed)
        self.assertEqual(' '.join(line.split()), ' '.join(' '.join(printed).split()))

    def test_a_segment_longer_than_the_line_is_never_cut(self):
        giant = 'iface.' + 'x' * 90 + '.v1'
        printed = manifest.phone('REFUSED %s: no installed provider' % giant)
        self.assertTrue(any('x' * 90 in p for p in printed), printed)
        self.assertTrue(all(len(p) <= WIDTH for p in printed if 'x' * 90 not in p), printed)

    def test_every_message_the_check_can_print_fits_with_a_long_key(self):
        release = {'schema_version': 1, 'component': 'im2', 'release': 'a' * 40, 'provides': [],
                   'consumes': [{'key': LONG, 'min_revision': 3}],
                   'implements': [{'key': LONG.replace('.v12', '.v1'), 'revision': 1, 'note': 'n'}]}
        boxes = [{}, {'refdata': {'schema_version': 1, 'component': 'refdata', 'release': 'a' * 40, 'consumes': [],
                                  'provides': [{'key': LONG.replace('.v12', '.v11'), 'revision': 1,
                                                'schema_sha256': 'b' * 64}]}},
                 {'refdata': {'schema_version': 1, 'component': 'refdata', 'release': 'a' * 40, 'consumes': [],
                              'provides': [{'key': LONG, 'revision': 1, 'schema_sha256': 'b' * 64}]}}]
        seen = 0
        for box in boxes:
            for first in (False, True):
                for _, line in manifest.check(release, box, first_release=first):
                    seen += 1
                    printed = manifest.phone(line)
                    with self.subTest(line=line):
                        self.assertTrue(all(len(p) <= WIDTH for p in printed), printed)
        self.assertGreaterEqual(seen, 6)


class TheCommandPrints(unittest.TestCase):
    def test_check_interfaces_prints_phone_lines(self):
        import json
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / 'im2.json'
            release.write_text(json.dumps({'schema_version': 1, 'component': 'im2', 'release': 'a' * 40, 'provides': [],
                                           'consumes': [{'key': LONG, 'min_revision': 3}]}), encoding='utf-8')
            done = subprocess.run([sys.executable, str(ROOT / 'tools' / 'office_release.py'), 'check-interfaces',
                                   '--release', str(release), '--installed', str(Path(tmp) / 'none')],
                                  capture_output=True, text=True)
        self.assertEqual(2, done.returncode, done.stderr)
        self.assertTrue(all(len(line) <= WIDTH for line in done.stdout.splitlines()), done.stdout)
        self.assertIn('...', done.stdout)
        self.assertNotIn('Traceback', done.stderr)

if __name__ == '__main__':
    unittest.main()
