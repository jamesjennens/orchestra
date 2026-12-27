"""Gap tests closing baseline mutation survivors in claim_limit.py."""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import claim_limit  # noqa: E402


class ClaimLimitGapTests(unittest.TestCase):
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
