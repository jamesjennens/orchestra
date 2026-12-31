"""kittrial-5bb.592 r9: codexrev's short delta REQUEST CHANGES on r8 (2026-12-05 08:33Z), the pure parts.

comments-key-and-calendar (MUST):
- the projected aggregate keys (_labels, _deps, _comments, _blocking_dependents) must be PRESENT: an absent key is not an
  explicit SQL null. Only array aggregates accept null and [].
- each comment carries its members (id, issue_id, text, created_at as strings; author a string or null): an empty
  object is refused;
- the batch clock is a real calendar time (a leap day in a leap year passes; 2026-02-29 and 2026-04-31 do not).
deterministic-pins (SHOULD): the clock takes at most six fractional digits.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402

ROW = {'id': 'alpha-1', 'title': 't', 'status': 'closed', 'priority': 2, 'issue_type': 'task',
       'created_at': '2026-12-04 10:00:00.000000', 'updated_at': '2026-12-04 10:00:00.000000',
       '_labels': None, '_deps': None, '_comments': None, '_blocking_dependents': 0}
COMMENT = {'id': 'c-1', 'issue_id': 'alpha-1', 'author': 'a', 'text': 'Kind: contribution-review-v1', 'created_at':
           '2026-12-04 10:00:00.000000'}


def rows(row):
    return direct.export_rows({'alpha/rows': [row]}, 'alpha')


class ProjectedKeys(unittest.TestCase):
    def test_an_absent_projected_key_is_refused_explicit_null_and_empty_are_not(self):
        self.assertEqual(['alpha-1'], [r['id'] for r in rows(dict(ROW))])
        self.assertEqual(['alpha-1'], [r['id'] for r in rows(dict(ROW, _labels=[], _deps=[], _comments=[]))])
        for key in ('_labels', '_deps', '_comments', '_blocking_dependents'):
            with self.subTest(absent=key), self.assertRaises(ValueError):
                row = dict(ROW); row.pop(key)
                rows(row)

    def test_each_comment_carries_its_members(self):
        self.assertEqual(1, len(rows(dict(ROW, _comments=[dict(COMMENT)]))[0]['comments']))
        self.assertEqual(1, len(rows(dict(ROW, _comments=[dict(COMMENT, author=None)]))[0]['comments']))
        for comment in ({}, dict(COMMENT, id=None), dict(COMMENT, text=None), dict(COMMENT, issue_id=7),
                        dict(COMMENT, created_at=None), dict(COMMENT, author=5),
                        {k: v for k, v in COMMENT.items() if k != 'text'}):
            with self.subTest(comment=comment), self.assertRaises(ValueError):
                rows(dict(ROW, _comments=[comment]))


class Calendar(unittest.TestCase):
    def clock(self, value):
        return direct.batch_clock({'_/clock': [{'t': value}]})

    def test_a_real_leap_day_passes_an_impossible_date_does_not(self):
        self.assertEqual('2028-02-29 10:00:00.123456', self.clock('2028-02-29 10:00:00.123456'))
        self.assertEqual('2026-12-05 08:00:00', self.clock('2026-12-05 08:00:00'))
        for bad in ('2026-02-29 10:00:00', '2026-04-31 10:00:00', '2026-06-31 00:00:00', '2100-02-29 00:00:00'):
            with self.subTest(clock=bad), self.assertRaises(ValueError):
                self.clock(bad)

    def test_at_most_six_fractional_digits(self):
        self.assertEqual('2026-12-05 08:00:00.123456', self.clock('2026-12-05 08:00:00.123456'))
        for bad in ('2026-12-05 08:00:00.1234567', '2026-12-05 08:00:00.', '2026-12-05 08:00:00.12a'):
            with self.subTest(clock=bad), self.assertRaises(ValueError):
                self.clock(bad)


if __name__ == '__main__':
    unittest.main()
