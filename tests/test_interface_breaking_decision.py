"""Decision-backed revisions of draft-designated interface keys."""
import unittest

import interface_records as ir
import test_interfaces as fixture


DRAFT_KEY = 'iface.quotes-draft.v1'
DECISION = 'prog-break-decision'
BREAKING = {'rule': 'additive-within-major', 'change': 'breaking-by-decision'}


class BreakingDecisionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.InterfaceCase(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.native.seed(DECISION, issue_type='decision')

    def get(self, key):
        f = self.fixture
        return ir.get(f.native.rows, key, [f.native.actor])

    def revision(self, key=DRAFT_KEY, **overrides):
        f = self.fixture
        first = f.apply(fixture.payload(key=key, operation_id='initial-' + key))
        f.accept(self.get(key)['proposed'], operation='accept-' + key)
        current = self.get(key)['record']
        self.assertEqual(first['revision'] + 1, current['revision'])
        revision = fixture.payload(key=key, operation='revise', operation_id='breaking-' + key,
                                   revision=current['revision'] + 1, expected_sha256=current['sha256'],
                                   compatibility=BREAKING, decision_record=DECISION)
        revision.update(overrides)
        return revision

    def assert_refused(self, revision, reason, ctx=None):
        f = self.fixture
        journal = f.path / '.interface-requests'
        previous = sorted(journal.glob('*.json'))
        writes = len(f.native.writes())
        with self.assertRaisesRegex(ValueError, reason):
            f.apply(revision, ctx=ctx)
        self.assertEqual(writes, len(f.native.writes()))
        self.assertEqual(previous, sorted(journal.glob('*.json')))

    def test_breaking_by_decision_keeps_the_citation_in_the_reviewed_record(self):
        f = self.fixture
        key = 'iface.quotes-draft.preview.v1'
        revision = self.revision(key)
        old = self.get(key)['record']
        result = f.apply(revision)
        pending = self.get(key)['proposed']
        self.assertEqual(old, self.get(key)['record'])
        self.assertNotIn('decision_record', old)
        self.assertEqual(DECISION, pending['decision_record'])
        self.assertEqual(BREAKING, pending['compatibility'])
        self.assertEqual(result['sha256'], pending['sha256'])
        with self.assertRaisesRegex(ValueError, 'hash'):
            ir.validate_entry(dict(pending, decision_record='prog-another-decision'))
        f.accept(pending, operation='accept-breaking')
        current = self.get(key)['record']
        self.assertEqual(DECISION, current['decision_record'])
        self.assertEqual(BREAKING, current['compatibility'])

    def test_breaking_by_decision_requires_a_native_decision_id(self):
        revision = self.revision()
        for supplied in ({}, {'decision_record': None}, {'decision_record': 'prog/another'}):
            with self.subTest(supplied=supplied):
                missing = dict(revision)
                del missing['decision_record']
                self.assert_refused(dict(missing, **supplied), r'breaking-by-decision requires decision_record')

    def test_breaking_by_decision_rejects_unknown_and_foreign_decisions(self):
        self.fixture.area.seed('area-decision', issue_type='decision')
        revision = self.revision()
        for issue in ('prog-unknown-decision', 'area-decision'):
            with self.subTest(issue=issue):
                self.assert_refused(dict(revision, decision_record=issue), r'decision_record.*exist.*program')

    def test_breaking_by_decision_requires_the_native_decision_type(self):
        f = self.fixture
        f.native.seed('prog-labelled-task', labels=['decision'])
        self.assert_refused(self.revision(decision_record='prog-labelled-task'),
                            r'decision_record.*issue type decision')

    def test_frozen_and_lookalike_keys_refuse_breaking_by_decision(self):
        for key in ('iface.quotes.v1', 'iface.quotes-drafting.v1', 'iface.quotes.draft.v1'):
            with self.subTest(key=key):
                self.assert_refused(self.revision(key, state='draft'), r'breaking-by-decision.*-draft\.')

    def test_breaking_by_decision_refuses_revoked_program_read_on_a_cached_snapshot(self):
        revision = self.revision()
        allowed = {'prog', 'area'}
        f = self.fixture
        ctx = ir.ProgramContext('prog', f.projects.get, operators=[f.native.actor], may_read=allowed.__contains__)
        ctx.prepare(revision)
        self.assertIn('prog', ctx.cache)
        allowed.remove('prog')
        self.assert_refused(revision, r'Program snapshot is unavailable.*decision_record', ctx)

    def test_breaking_by_decision_refuses_a_failed_program_export(self):
        revision = self.revision()
        del self.fixture.projects['prog']
        self.assert_refused(revision, r'Program snapshot is unavailable.*decision_record')

    def test_breaking_by_decision_cannot_replace_initial_on_a_new_draft_key(self):
        self.assert_refused(fixture.payload(key=DRAFT_KEY, compatibility=BREAKING, decision_record=DECISION),
                            r'breaking-by-decision.*later revision')

    def test_acceptance_rechecks_the_reviewed_records_decision(self):
        f = self.fixture
        f.apply(self.revision())
        pending = self.get(DRAFT_KEY)['proposed']
        f.native.row(DECISION)['issue_type'] = 'task'
        writes = len(f.native.writes())
        with self.assertRaisesRegex(ValueError, r'decision_record.*issue type decision'):
            f.accept(pending, operation='accept-retyped-decision')
        self.assertEqual(writes, len(f.native.writes()))
        self.assertEqual(pending, self.get(DRAFT_KEY)['proposed'])
