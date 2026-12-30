"""Gap tests closing baseline mutation survivors in record_acceptance.py."""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import record_acceptance  # noqa: E402


class RecordAcceptanceGapTests(unittest.TestCase):
    def _base(self, **overrides):
        kwargs = {
            'can_coordinate': True,
            'approval_by_another_party': False,
            'waiting': True,
            'by_agent': False,
            'agent_head': 'agent_0123456789abcdef',
            'delegation_covers_kind': True,
            'delegation_refused': False,
            'delegation_unreadable': False,
            'delegation_missing': False,
            'proposer_known': True,
            'caller_parties': ('party-a',),
            'draft_parties': ('party-b',),
            'own_draft': False,
            'own_party': False,
            'independent_hold': False,
        }
        kwargs.update(overrides)
        return kwargs

    def test_coordinator_and_waiting_gates_refuse_unauthorized_or_settled_records(self):
        self.assertEqual((True, ''), record_acceptance.decide(**self._base()))
        may, reason = record_acceptance.decide(**self._base(can_coordinate=False))
        self.assertFalse(may)
        self.assertTrue(reason)

        may_wait, reason_wait = record_acceptance.decide(**self._base(waiting=False))
        self.assertFalse(may_wait)
        self.assertEqual(record_acceptance.NOTHING_WAITING_REASON, reason_wait)

    def test_agent_delegation_gates_fail_closed_on_missing_head_unreadable_or_refused_delegation(self):
        cases = (
            ('missing decision_id', {'delegation_missing': True}),
            ('empty agent_head', {'agent_head': ''}),
            ('non-str agent_head', {'agent_head': None}),
            ('unreadable delegation', {'delegation_unreadable': True}),
            ('refused despite covers_kind', {'delegation_refused': True, 'delegation_covers_kind': True}),
            ('covers_kind is None', {'delegation_covers_kind': None}),
            ('covers_kind is truthy non-bool', {'delegation_covers_kind': 1}),
        )
        for label, patch in cases:
            with self.subTest(case=label):
                may, reason = record_acceptance.decide(**self._base(by_agent=True, **patch))
                self.assertFalse(may)
                self.assertTrue(reason)

    def test_agent_draft_rules_block_unknown_proposer_and_own_draft_and_allow_when_other_party_off(self):
        may_unknown, reason_unknown = record_acceptance.decide(
            **self._base(by_agent=True, proposer_known=False)
        )
        self.assertFalse(may_unknown)
        self.assertTrue(reason_unknown)

        may_own, reason_own = record_acceptance.decide(
            **self._base(by_agent=True, own_draft=True, approval_by_another_party=False)
        )
        self.assertFalse(may_own)
        self.assertTrue(reason_own)

        # When approval_by_another_party is off, a delegated agent may accept another actor's draft
        # even if caller and draft belong to the same party.
        self.assertEqual(
            (True, ''),
            record_acceptance.decide(
                **self._base(
                    by_agent=True,
                    approval_by_another_party=False,
                    caller_parties=('party-a',),
                    draft_parties=('party-a',),
                    own_party=True,
                )
            ),
        )

    def test_approval_by_another_party_enforces_party_overlap_independent_hold_own_party_and_empty_parties(self):
        self.assertEqual(
            (True, ''),
            record_acceptance.decide(**self._base(approval_by_another_party=True)),
        )
        cases = (
            ('party overlap', {'caller_parties': ('party-a',), 'draft_parties': ('party-a',)}),
            ('independent_hold', {'independent_hold': True}),
            ('own_party flag', {'own_party': True}),
            ('empty draft_parties', {'draft_parties': ()}),
            ('empty string only in draft_parties', {'draft_parties': ('',)}),
        )
        for label, patch in cases:
            with self.subTest(case=label):
                may, reason = record_acceptance.decide(**self._base(approval_by_another_party=True, **patch))
                self.assertFalse(may)
                self.assertTrue(reason)
        # Empty string in both caller and draft must not invent a spurious party overlap.
        self.assertEqual(
            (True, ''),
            record_acceptance.decide(
                **self._base(
                    approval_by_another_party=True,
                    caller_parties=('', 'party-a'),
                    draft_parties=('', 'party-b'),
                )
            ),
        )


if __name__ == '__main__':
    unittest.main()
