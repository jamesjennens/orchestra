"""Gap tests closing baseline mutation survivors in claim_limit.py."""
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import claim_limit  # noqa: E402


class ClaimLimitGapTests(unittest.TestCase):
    def test_lowered_limit_counts_all_unnamed_tasks(self):
        held = [{'id': 'task-%d' % i} for i in range(claim_limit.NAMED_MAX + 2)]
        shown = ', '.join(row['id'] for row in held[:claim_limit.NAMED_MAX])
        for more in (0, 3):
            with self.subTest(more=more):
                sentence = claim_limit.check(1, held, more=more, blocked=[{'id': 'blocked'}])
                self.assertIn('holds %d claimed' % (len(held) + more), sentence)
                self.assertIn('it holds %s and %d more.' % (shown, 2 + more), sentence)

    def test_negative_more_counts_as_zero(self):
        held = [{'id': 'task'}]
        blocked = [{'id': 'blocked'}] * (claim_limit.BLOCKED_SLACK + 1)
        for limit, active, waiting in ((1, held, []), (1, [], blocked), (0, [], [])):
            with self.subTest(limit=limit, active=active):
                expected = claim_limit.refusal(limit, active, blocked=waiting)
                self.assertEqual(expected, claim_limit.refusal(limit, active, more=-2, blocked=waiting))
                self.assertEqual(expected, claim_limit.check(limit, active, more=-2, blocked=waiting))

    def test_unlisted_tasks_count_toward_the_hard_cap(self):
        blocked = [{'id': 'b%d' % n} for n in range(claim_limit.hard_cap(3) - 1)]
        self.assertIsNone(claim_limit.check(3, [], blocked=blocked))
        self.assertIsNotNone(claim_limit.check(3, [], more=1, blocked=blocked))

    def test_check_passes_zero_to_refusal_for_negative_more(self):
        held = [{'id': 'task'}]
        with patch.object(claim_limit, 'refusal') as refusal:
            claim_limit.check(1, held, more=-2)
            refusal.assert_called_once_with(1, held, 0, blocked=[])

    def test_default_limit_reads_a_stored_boolean_as_the_default_and_keeps_the_top_bound(self):
        # default_limit docstring: a stored value that is not a whole number reads as DEFAULT_LIMIT,
        # and one inside the editable bounds is kept. validate_limit's own bounds are pinned by
        # test_claim_limit.ClaimLimitUnitTests.test_the_setting_is_validated_inside_its_bounds.
        self.assertEqual(claim_limit.LIMIT_MAX, claim_limit.default_limit({'claim_limit': claim_limit.LIMIT_MAX}))
        for stored in (True, False):
            with self.subTest(stored=stored):
                value = claim_limit.default_limit({'claim_limit': stored})
                self.assertIs(type(value), int)
                self.assertEqual(claim_limit.DEFAULT_LIMIT, value)

    def test_unreadable_status_still_counts_and_boolean_blockers_do_not_exempt(self):
        missing_status = {'id': 'task-1', 'status': None, 'review_state': 'none'}
        self.assertTrue(claim_limit.counted(missing_status))
        self.assertEqual([missing_status], claim_limit.held_undelivered([missing_status]))
        bool_blocker = {'id': 'task-2', 'status': 'in_progress', 'review_state': 'none', 'blocking_items': True}
        self.assertFalse(claim_limit.blocked(bool_blocker))
        self.assertEqual([bool_blocker], claim_limit.held_against_limit([bool_blocker]))


if __name__ == '__main__':
    unittest.main()
