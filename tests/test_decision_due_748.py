"""kittrial-5bb.748 slice 1: the pure decision due-date module (PLAN-k748-r2 sections 3.1, 4 and 6).

The pattern table is PLAN-k748-r2 section 4's 71 cases, copied from pattern_probe_r2.py's CASES. The branch
tests follow section 3.1's ordered table: 1, 2a-2e, 3 and the remainder. Every test begins by checking that the
module exists, so at base each one FAILs rather than ERRORs.
"""
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
try:
    import decision_due
except ImportError:
    decision_due = None

MISSING = 'decision_due.py is missing (kittrial-5bb.748)'
NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
PAST = '2026-12-22T11:00:00Z'
FUTURE = '2026-12-22T13:00:00Z'
DATED = 'Release czyp ships in the Saturday slot.'
UNDATED = 'Keep the read-only gate.'
EXPECTED_REASONS = ('decision-due-overdue', 'decision-due-missing', 'decision-owner-missing',
                    'decision-due-unreadable')


def decision(due_at=None, assignee=None, text=UNDATED, labels=None, status='open', issue_type='decision',
             created_at='2026-12-20T09:00:00Z', task='dd-1', title='Decision record'):
    row = {'id': task, 'title': title, 'description': text, 'issue_type': issue_type, 'status': status,
           'assignee': assignee, 'labels': list(labels or []), 'created_at': created_at, 'comments': []}
    if due_at is not None:
        row['due_at'] = due_at
    return row


def item(reasons, role='coordinator', recipient=None, due_at=None, task='dd-1'):
    return {'task': task, 'role': role, 'recipient': recipient, 'source': None, 'due_at': due_at,
            'reasons': list(reasons)}


P = '2026-12-21T12:00:00Z'   # r1's table
C = '2026-12-22T09:00:00Z'   # agy's cases
# (id, text, created_at, expected, class): class is the plan's label for the row.
CASES = [
    ('P01', 'Release czyp ships in the Saturday slot.', P, True, 'match'),
    ('P02', 'Cut the release on 2026-12-26 after the suite is green.', P, True, 'match'),
    ('P03', 'Deliver by 2026-12-28T18:00:00Z.', P, True, 'match (R1 only after F1)'),
    ('P04', 'Due Mon 12-28 18:00Z.', P, True, 'match'),
    ('P05', 'Ship by 12-28.', P, True, 'match'),
    ('P06', 'Freeze until Dec 31.', P, True, 'match'),
    ('P07', 'Freeze until 31 December.', P, True, 'match'),
    ('P08', 'Merge by the 28th.', P, True, 'match'),
    ('P09', 'Run it tomorrow morning.', P, True, 'match'),
    ('P10', 'Land it before EOD.', P, True, 'match'),
    ('P11', 'Start the rollout at 14:30.', P, True, 'match'),
    ('P12', 'Use the next maintenance window.', P, True, 'match'),
    ('P13', 'Book a release slot for the cut.', P, True, 'match'),
    ('P14', 'Decided in the review of Friday.', P, True, 'false positive, accepted'),
    ('P15', 'May 3 reviewers sign it?', P, True, 'false positive, accepted'),
    ('P16', 'Log line quoted: started at 10:38 and failed.', P, True, 'false positive, accepted'),
    ('P17', 'Compare with 2026-12-30 data when it exists.', P, True, 'false positive, accepted'),
    ('P18', 'Decided on 2026-12-20 in the stall triage.', P, False, 'no match'),
    ('P19', 'Supersedes: decision:rel-2026-12-30', P, False, 'no match'),
    ('P20', 'Base is main 2bf223b48 at 2bf223b4.', P, False, 'no match'),
    ('P21', 'Budget is 1-3 office days and 5-15% of time.', P, False, 'no match'),
    ('P22', 'The merge slot is an internal record.', P, False, 'no match'),
    ('P23', 'Every licence slot is counted.', P, False, 'no match'),
    ('P24', 'The suite slot rule applies.', P, False, 'no match'),
    ('P25', "Use today's main for the base.", P, False, 'no match'),
    ('P26', 'Sun and Sat are not dates here.', P, False, 'no match'),
    ('P27', 'We may 2x the cap later.', P, False, 'no match'),
    ('P28', 'Ship it in two days.', P, False, 'false negative, accepted'),
    ('P29', 'Do it at the next slot.', P, False, 'false negative, accepted'),
    ('P30', 'Cut it on 2027-02-30.', P, False, 'no match (F3/F9: not a calendar date)'),
    ('C01', 'Rotate the staging signing keys by 26/12/2026.', C, False, 'false negative, accepted (slash date)'),
    ('C02', 'Cut the release branch on 2026/12/28 after freeze.', C, False, 'false negative, accepted (slash date)'),
    ('C03', 'Verify the backup restore by 12/28/2026.', C, False, 'false negative, accepted (slash date)'),
    ('C04', 'Complete the legacy schema migration before Q1 2027.', C, False, 'false negative, accepted (quarter)'),
    ('C05', 'Decommission the v1 webhook endpoint in Q1.', C, False, 'false negative, accepted (quarter)'),
    ('C06', 'Hold all production database migrations through week 52.', C, False, 'false negative, accepted (week)'),
    ('C07', 'Ship the billing reconciliation fix in W52.', C, False, 'false negative, accepted (week)'),
    ('C08', 'Open the production switch-on at 09:00 GMT.', C, True, 'match'),
    ('C09', 'Target cutover 18:00 GMT with rollback owner on call.', C, True, 'match (F6 zone)'),
    ('C10', 'Freeze deploys 14:00 CET across all EU nodes.', C, True, 'match (F6 zone)'),
    ('C11', 'Complete handoff 09:30 PT before the morning standup.', C, True, 'match (F6 zone)'),
    ('C12', 'Deliver the final signed bundle 2026-12-28T18:00:00-05:00.', C, True, 'match'),
    ('C13', 'Keep retry cap at 3. Quoted log: 2026-12-22T08:41:10Z WARN pool exhausted.', C, True,
     'false positive, accepted (same-day R1)'),
    ('C14', 'Keep retry cap at 3. Quoted log: 2026-12-21T23:55:00Z ERROR timeout.', C, False, 'no match'),
    ('C14b', 'Keep retry cap at 3. Quoted log: 2026-12-21T23:15:02Z ERROR timeout.', C, False,
     'no match (F1 regression)'),
    ('C14c', 'Decided on 2026-12-20T14:05:30Z in the stall triage.', C, False, 'no match (F1 regression)'),
    ('C15', 'Drop the lock file on crash. Log snippet: "worker exited at 03:12 with code 1".', C, True,
     'false positive, accepted (quoted at HH:MM)'),
    ('C16', 'Decided on 2026-12-22 in triage: keep the read-only gate.', C, True,
     'false positive, accepted (same-day R1)'),
    ('C17', 'Recorded on 12-20 after stall triage: require two sign-offs.', C, True,
     'false positive, accepted (R2 has no year)'),
    ('C18', 'Run the smoke suite on Mondays as standing policy.', C, True, 'false positive, accepted (R3)'),
    ('C19', 'Resume non-critical backfills after the 28th.', C, True, 'match (F6 R6 after)'),
    ('C20', 'Freeze public API changes until dec 31.', C, True, 'match (F6 R5 lowercase)'),
    ('C21', 'Sign off the release checklist by noon UTC.', C, False, 'false negative, accepted (noon)'),
    ('C22', 'Re-verify the failover runbook within 48 hours.', C, False,
     'false negative, accepted (counted hours, as P28)'),
    ('C23', 'Hold non-emergency merges during the holiday freeze window.', C, True, 'match (F6 R9 freeze)'),
    ('C24', 'Reject invalid placeholder dates like 2026-02-30 or by 02-30.', C, False,
     'no match (F6 R2 calendar)'),
    ('C25', 'Target sign-off by 5pm ET for the dry run.', C, False, 'false negative, accepted (5pm)'),
    ('N01', 'Ship at 18:00Z.', C, True, 'match (F1: still matches)'),
    ('N02', 'Recorded 2026-12-20T09:15:02Z in the log.', C, False, 'no match (F1 regression, second)'),
    ('N03', 'Cut it on 2027-02-28.', P, True, 'match (pair of P30)'),
    ('N04', 'Reply by 04-31.', C, False, 'no match (F6 R2 calendar)'),
    ('N05', 'Reply by 02-29.', C, True, 'match (R2 has no year, so 02-29 counts)'),
    ('N06', 'Freeze until March 3.', C, True, 'match'),
    ('N07', 'Freeze until march 3.', C, False, 'false negative, accepted (march stays case-sensitive)'),
    ('N08', 'Do not march 2 lanes through the gate.', C, False, 'no match (verb)'),
    ('N09', 'Ship by 5 jan.', C, True, 'match (F6 R5 lowercase, day first)'),
    ('N10', 'Settle it due the 3rd.', C, True, 'match (F6 R6 due)'),
    ('N11', 'Book the blackout window for the cut.', C, True, 'match (F6 R9 blackout)'),
    ('N12', 'Switch at 18:00 CEST.', C, True, 'match (F6 zone)'),
    ('N13', 'Ship 18:00 BST on the day.', C, True, 'match (F6 zone)'),
    ('N14', 'Decided on 2026-12-20 in the stall triage.', 'not-a-time', True,
     'match (unreadable created_at counts)'),
]


class Case(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(decision_due, MISSING)

    def attention(self, row, now=NOW):
        # BR-2 (r2): a ValueError escaping attention() is the property under test (one bad due_at never aborts
        # a read), so it is reported as a failure, not an error.
        try:
            return decision_due.attention(row, now)
        except ValueError as error:
            self.fail('one bad row aborted the read: %s: %s' % (type(error).__name__, error))


class ReasonContractTests(Case):
    def test_the_reason_codes_are_exactly_the_contract_list(self):
        self.assertEqual(decision_due.DECISION_DUE_REASONS, EXPECTED_REASONS)
        self.assertEqual(decision_due.SUPPRESS_LABEL, 'no-dated-action')

    def test_every_reason_code_is_named_in_the_cli_contract(self):
        contract = (KIT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8')
        for code in EXPECTED_REASONS + ('no-dated-action',):
            with self.subTest(code=code):
                self.assertIn('`%s`' % code, contract)

    def test_every_reason_the_branches_emit_is_a_listed_code(self):
        rows = [decision(due_at='nonsense'), decision(due_at=PAST, assignee='op-a'), decision(due_at=PAST),
                decision(due_at=FUTURE), decision(text=DATED), decision(text=DATED, assignee='op-a')]
        seen = set()
        for row in rows:
            found = self.attention(row)
            self.assertIsNotNone(found, row)
            seen.update(found['reasons'])
        self.assertEqual(seen, set(EXPECTED_REASONS))
        self.assertLessEqual(seen, set(decision_due.DECISION_DUE_REASONS))


class PatternTableTests(Case):
    """PLAN-k748-r2 section 4: the 71 cases, each with its own created_at."""

    def test_the_section_4_table(self):
        self.assertEqual(len(CASES), 71)
        for cid, text, created, expected, label in CASES:
            with self.subTest(case=cid, label=label):
                row = decision(text=text, created_at=created, title='Decision')
                self.assertEqual(decision_due.names_date_or_slot(row), expected, text)

    def test_title_and_description_are_both_scanned(self):
        self.assertTrue(decision_due.names_date_or_slot(decision(text='', title=DATED)))
        self.assertTrue(decision_due.names_date_or_slot(decision(text=DATED, title='Decision')))
        self.assertFalse(decision_due.names_date_or_slot(decision(text=UNDATED, title='Decision')))

    def test_labels_comments_and_fields_are_not_scanned(self):
        row = decision(text=UNDATED, labels=['Saturday slot'])
        row['comments'] = [{'id': 'c1', 'text': DATED, 'author': 'x', 'created_at': PAST}]
        row['notes'] = DATED
        self.assertFalse(decision_due.names_date_or_slot(row))

    def test_r1_counts_only_on_or_after_the_creation_date(self):
        text = 'Cut it on 2026-12-21.'
        self.assertTrue(decision_due.names_date_or_slot(decision(text=text, created_at='2026-12-21T23:59:59Z')))
        self.assertTrue(decision_due.names_date_or_slot(decision(text=text, created_at='2026-12-20T00:00:00Z')))
        self.assertFalse(decision_due.names_date_or_slot(decision(text=text, created_at='2026-12-22T00:00:00Z')))
        # The UTC date part: 2026-12-22T01:00+05:00 is 2026-12-21T20:00Z.
        self.assertTrue(decision_due.names_date_or_slot(decision(text=text, created_at='2026-12-22T01:00:00+05:00')))

    def test_an_unreadable_creation_time_lets_r1_count(self):
        text = 'Decided on 2026-12-20 in the stall triage.'
        for created in ('not-a-time', None, '', '2026-12-21T12:00:00', 17):
            with self.subTest(created=created):
                self.assertTrue(decision_due.names_date_or_slot(decision(text=text, created_at=created)))

    def test_the_calendar_checks(self):
        cases = [('Cut it on 2027-02-30.', False), ('Cut it on 2027-02-28.', True),
                 ('Reply by 02-30.', False), ('Reply by 04-31.', False), ('Reply by 02-29.', True),
                 ('Reply by 06-31 or 09-31 or 11-31.', False), ('Skip by 02-30 and deliver by 03-01.', True)]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(decision_due.names_date_or_slot(decision(text=text, created_at=PAST)), expected)

    def test_r1_reads_past_a_refused_date_to_a_later_valid_one(self):
        # BR-3 (r2): an invalid or pre-creation R1 date is skipped, and a later valid R1 date in the same text
        # still counts. Only R1 can match each text, so a mutant that stops at the first refused date FAILs.
        created = '2026-12-22T12:00:00Z'
        cases = [('Ignore 2027-02-30. Ship 2027-03-01.', True),         # invalid calendar date, then valid
                 ('Decided on 2026-12-20. Ship on 2026-12-28.', True),  # before creation, then after
                 ('Ignore 2027-02-30. Decided on 2026-12-20.', False)]  # both refused
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(decision_due.names_date_or_slot(decision(text=text, created_at=created)), expected)

    def test_the_patterns_are_compiled_at_import(self):
        patterns = [value for name, value in vars(decision_due).items()
                    if isinstance(value, re.Pattern)]
        listed = getattr(decision_due, 'PATTERNS', None)
        self.assertIsNotNone(listed, 'decision_due.PATTERNS names the compiled rules')
        self.assertEqual([name for name, _ in listed], ['R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7', 'R8', 'R9'])
        for name, pattern in listed:
            with self.subTest(rule=name):
                self.assertIsInstance(pattern, re.Pattern)
                self.assertTrue(pattern.flags & re.ASCII)
        self.assertTrue(patterns or listed)


class BranchTests(Case):
    """PLAN-k748-r2 section 3.1, one test per row of the table."""

    def test_1_a_closed_decision_gives_none(self):
        for due in (None, PAST, 'nonsense'):
            with self.subTest(due=due):
                self.assertIsNone(self.attention(decision(due_at=due, text=DATED, status='closed')))

    def test_1_a_task_row_with_a_due_date_gives_none(self):
        for due in (PAST, FUTURE, 'nonsense'):
            with self.subTest(due=due):
                self.assertIsNone(self.attention(decision(due_at=due, text=DATED, issue_type='task')))

    def test_1_event_and_gate_rows_labelled_decision_give_none(self):
        for kind in ('event', 'gate'):
            with self.subTest(kind=kind):
                self.assertIsNone(self.attention(decision(due_at=PAST, text=DATED, issue_type=kind,
                                                          labels=['decision'])))

    def test_1_a_label_or_a_type_makes_a_decision(self):
        by_label = decision(due_at=PAST, issue_type='task', labels=['decision'])
        by_type = decision(due_at=PAST, issue_type='decision', labels=[])
        for row in (by_label, by_type):
            with self.subTest(row=row['issue_type']):
                self.assertEqual(self.attention(row), item(['decision-due-overdue', 'decision-owner-missing'],
                                                           due_at=PAST))

    def test_2a_an_unreadable_due_date(self):
        for due in ('nonsense', '2026-12-26', '2026-12-26 14:00:00Z', '2026-12-26T14:00Z', ' 2026-12-26T14:00:00Z',
                    '9999-12-31T23:59:59-23:59', 'x' * 41, 0, False, 17, ['2026-12-26T14:00:00Z']):
            with self.subTest(due=due):
                for assignee in (None, 'op-a'):
                    self.assertEqual(self.attention(decision(due_at=due, assignee=assignee, text=DATED)),
                                     item(['decision-due-unreadable']))

    def test_2a_a_blank_due_date_is_not_set(self):
        for due in ('', '   '):
            with self.subTest(due=due):
                self.assertIsNone(self.attention(decision(due_at=due, assignee='op-a', text=UNDATED)))
                self.assertEqual(self.attention(decision(due_at=due, assignee='op-a', text=DATED)),
                                 item(['decision-due-missing']))

    def test_2b_overdue_and_owned(self):
        self.assertEqual(self.attention(decision(due_at=PAST, assignee='op-a')),
                         item(['decision-due-overdue'], role='assignee', recipient='op-a', due_at=PAST))

    def test_2b_due_exactly_now_is_overdue_and_a_microsecond_later_is_not(self):
        # Whole items, never an index into the result (BR-2): a mutant that returns None FAILs, not ERRORs.
        due = NOW.isoformat()
        self.assertEqual(self.attention(decision(due_at=due, assignee='op-a')),
                         item(['decision-due-overdue'], role='assignee', recipient='op-a', due_at=due))
        later = (NOW + timedelta(microseconds=1)).isoformat()
        self.assertIsNone(self.attention(decision(due_at=later, assignee='op-a')))

    def test_2b_an_offset_due_date_is_compared_as_an_instant(self):
        # 12:30+01:00 is 11:30Z, before NOW.
        due = '2026-12-22T12:30:00+01:00'
        self.assertEqual(self.attention(decision(due_at=due, assignee='op-a'))['reasons'], ['decision-due-overdue'])

    def test_2c_overdue_and_unowned(self):
        self.assertEqual(self.attention(decision(due_at=PAST)),
                         item(['decision-due-overdue', 'decision-owner-missing'], due_at=PAST))

    def test_2d_future_and_unowned(self):
        self.assertEqual(self.attention(decision(due_at=FUTURE)), item(['decision-owner-missing'], due_at=FUTURE))

    def test_2e_future_and_owned_gives_none(self):
        for text in (UNDATED, DATED):
            with self.subTest(text=text):
                self.assertIsNone(self.attention(decision(due_at=FUTURE, assignee='op-a', text=text)))

    def test_3_undated_with_dated_text(self):
        self.assertEqual(self.attention(decision(text=DATED)),
                         item(['decision-due-missing', 'decision-owner-missing']))
        self.assertEqual(self.attention(decision(text=DATED, assignee='op-a')), item(['decision-due-missing']))

    def test_3_undated_with_undated_text_gives_none(self):
        for assignee in (None, 'op-a'):
            with self.subTest(assignee=assignee):
                self.assertIsNone(self.attention(decision(text=UNDATED, assignee=assignee)))


class LabelTests(Case):
    """no-dated-action silences branch 3 only."""

    def test_the_label_leaves_every_branch_2_result_unchanged(self):
        for due, assignee in ((PAST, 'op-a'), (PAST, None), (FUTURE, None), (FUTURE, 'op-a'), ('nonsense', None)):
            for text in (UNDATED, DATED):
                with self.subTest(due=due, assignee=assignee, text=text):
                    plain = self.attention(decision(due_at=due, assignee=assignee, text=text))
                    labelled = self.attention(decision(due_at=due, assignee=assignee, text=text,
                                                       labels=['decision', 'no-dated-action']))
                    self.assertEqual(labelled, plain)

    def test_the_label_silences_branch_3(self):
        for assignee in (None, 'op-a'):
            with self.subTest(assignee=assignee):
                self.assertIsNotNone(self.attention(decision(text=DATED, assignee=assignee)))
                self.assertIsNone(self.attention(decision(text=DATED, assignee=assignee,
                                                          labels=['no-dated-action'])))


class OwnerTests(Case):
    """A blank assignee is no owner (F5)."""

    def test_a_blank_assignee_is_no_owner(self):
        for blank in (None, '', '   ', '\t', 7, ['op-a']):
            with self.subTest(assignee=blank):
                self.assertEqual(self.attention(decision(due_at=PAST, assignee=blank)),
                                 item(['decision-due-overdue', 'decision-owner-missing'], due_at=PAST))
                self.assertEqual(self.attention(decision(due_at=FUTURE, assignee=blank)),
                                 item(['decision-owner-missing'], due_at=FUTURE))
                self.assertEqual(self.attention(decision(text=DATED, assignee=blank)),
                                 item(['decision-due-missing', 'decision-owner-missing']))

    def test_a_padded_assignee_is_stripped(self):
        self.assertEqual(self.attention(decision(due_at=PAST, assignee=' op-a ')),
                         item(['decision-due-overdue'], role='assignee', recipient='op-a', due_at=PAST))


class CheapChecksFirstTests(Case):
    """F8: the text scan runs only on branch 3's path."""

    def test_the_scan_is_never_called_when_an_earlier_branch_decides(self):
        rows = [decision(due_at=PAST, text=DATED, status='closed'),
                decision(due_at=PAST, text=DATED, issue_type='task'),
                decision(due_at='nonsense', text=DATED),
                decision(due_at=PAST, assignee='op-a', text=DATED),
                decision(due_at=PAST, text=DATED),
                decision(due_at=FUTURE, text=DATED),
                decision(due_at=FUTURE, assignee='op-a', text=DATED),
                decision(text=DATED, labels=['no-dated-action'])]
        expected = [None, None, item(['decision-due-unreadable']),
                    item(['decision-due-overdue'], role='assignee', recipient='op-a', due_at=PAST),
                    item(['decision-due-overdue', 'decision-owner-missing'], due_at=PAST),
                    item(['decision-owner-missing'], due_at=FUTURE), None, None]
        with mock.patch.object(decision_due, 'names_date_or_slot', side_effect=AssertionError('scanned')):
            for row, want in zip(rows, expected):
                with self.subTest(row=row):
                    self.assertEqual(self.attention(row), want)

    def test_the_scan_runs_on_branch_3s_path(self):
        with mock.patch.object(decision_due, 'names_date_or_slot', return_value=True) as scan:
            self.assertEqual(self.attention(decision(text=UNDATED)),
                             item(['decision-due-missing', 'decision-owner-missing']))
        scan.assert_called_once()


if __name__ == '__main__':
    unittest.main()
