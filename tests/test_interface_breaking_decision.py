"""Decision-backed revisions of draft-designated interface keys."""
import json
import unittest
from unittest.mock import patch

import interface_records as ir
from requirements import canonical_bytes, content_hash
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

    def context(self, enabled=True):
        ctx = self.fixture.context()
        ctx.breaking_writes = enabled
        return ctx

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
            f.apply(revision, ctx=ctx or self.context())
        self.assertEqual(writes, len(f.native.writes()))
        self.assertEqual(previous, sorted(journal.glob('*.json')))

    def test_breaking_by_decision_keeps_the_citation_in_the_reviewed_record(self):
        f = self.fixture
        key = 'iface.quotes-draft.preview.v1'
        revision = self.revision(key)
        old = self.get(key)['record']
        result = f.apply(revision, ctx=self.context())
        pending = self.get(key)['proposed']
        self.assertEqual(old, self.get(key)['record'])
        self.assertNotIn('decision_record', old)
        self.assertEqual(DECISION, pending['decision_record'])
        self.assertEqual(BREAKING, pending['compatibility'])
        self.assertEqual(result['sha256'], pending['sha256'])
        with self.assertRaisesRegex(ValueError, 'hash'):
            ir.validate_entry(dict(pending, decision_record='prog-another-decision'))
        f.accept(pending, operation='accept-breaking', ctx=self.context())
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
        ctx.breaking_writes = True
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
        f.apply(self.revision(), ctx=self.context())
        pending = self.get(DRAFT_KEY)['proposed']
        f.native.row(DECISION)['issue_type'] = 'task'
        writes = len(f.native.writes())
        with self.assertRaisesRegex(ValueError, r'decision_record.*issue type decision'):
            f.accept(pending, operation='accept-retyped-decision', ctx=self.context())
        self.assertEqual(writes, len(f.native.writes()))
        self.assertEqual(pending, self.get(DRAFT_KEY)['proposed'])

    def test_default_off_preserves_the_old_register_and_unrelated_writes(self):
        f = self.fixture
        revision = self.revision()
        ordinary = f.apply(fixture.payload(operation_id='ordinary-initial'))
        self.assert_refused(revision, r'interface_breaking_writes.*off', f.context())

        parse = ir.parse_entry

        def old_reader(body):
            record = parse(body)
            if record is not None and (set(record) - {'attribution'} != set(ir.ENTRY_FIELDS)
                                       or record['compatibility']['change'] not in ('initial', 'additive')):
                return None
            return record

        with patch.object(ir.KIND, 'parse_entry', side_effect=old_reader):
            entries, incomplete = ir.catalog(f.native.rows, [f.native.actor])
            self.assertEqual([], incomplete)
            self.assertEqual({'accepted', 'draft-only'}, {entry['state'] for entry in entries})
            f.accept(f.entry()['proposed'], operation='ordinary-accept')
            current = f.entry()['record']
            self.assertEqual(ordinary['revision'] + 1, current['revision'])
            f.apply(fixture.payload(operation='revise', operation_id='ordinary-revise',
                                    revision=current['revision'] + 1, expected_sha256=current['sha256'],
                                    compatibility={'rule': 'additive-within-major', 'change': 'additive'}))
            f.apply(fixture.payload(key='iface.unrelated.v1', operation_id='unrelated-propose'))

    def test_switch_off_reads_existing_breaking_revision_and_refuses_accepting_it(self):
        f = self.fixture
        f.apply(self.revision(), ctx=self.context())
        pending = self.get(DRAFT_KEY)['proposed']
        self.assertEqual(DECISION, pending['decision_record'])
        journal = f.path / '.interface-requests'
        before = {path.name: path.read_bytes() for path in journal.glob('*.json')}
        writes = len(f.native.writes())
        with self.assertRaisesRegex(ValueError, r'interface_breaking_writes.*off'):
            f.accept(pending, operation='accept-while-off', ctx=self.context(False))
        self.assertEqual(writes, len(f.native.writes()))
        self.assertEqual(before, {path.name: path.read_bytes() for path in journal.glob('*.json')})
        self.assertEqual(pending, self.get(DRAFT_KEY)['proposed'])
        f.accept(pending, operation='accept-while-off', ctx=self.context())
        self.assertEqual(DECISION, self.get(DRAFT_KEY)['record']['decision_record'])

    def test_default_off_refuses_the_host_writer_before_a_receipt(self):
        f = self.fixture
        revision = self.revision()
        ctx = f.context()
        ctx.host_operator = f.native.actor
        journal = f.path / '.interface-requests'
        before = {path.name: path.read_bytes() for path in journal.glob('*.json')}
        writes = len(f.native.writes())
        with ir.context(ctx), self.assertRaisesRegex(ValueError, r'interface_breaking_writes.*off'):
            ir.apply_host(revision, f.native.actor, f.native, f.path, operators=[f.native.actor])
        self.assertEqual(writes, len(f.native.writes()))
        self.assertEqual(before, {path.name: path.read_bytes() for path in journal.glob('*.json')})

    def test_only_an_explicit_boolean_true_enables_interface_breaking_writes(self):
        import admin

        root = self.fixture.path
        marker = root / 'deployment.private.json'
        self.assertFalse(admin.interface_breaking_writes(root))
        for configured in ({'review_workflow_writes': True}, {'interface_breaking_writes': False},
                           {'interface_breaking_writes': 'true'}, {'interface_breaking_writes': 1},
                           {'interface_breaking_writes': True}):
            with self.subTest(configured=configured):
                marker.write_text(json.dumps(configured), encoding='utf-8')
                self.assertEqual(configured.get('interface_breaking_writes') is True,
                                 admin.interface_breaking_writes(root))

    def test_switch_off_refuses_automatic_deprecation_that_would_copy_breaking_shape(self):
        f = self.fixture
        f.apply(self.revision(), ctx=self.context())
        f.accept(self.get(DRAFT_KEY)['proposed'], operation='accept-breaking', ctx=self.context())
        successor = DRAFT_KEY.removesuffix('.v1') + '.v2'
        f.apply(fixture.payload(key=successor, replaces=DRAFT_KEY, operation_id='successor-propose'))
        pending = self.get(successor)['proposed']
        writes = len(f.native.writes())
        with self.assertRaisesRegex(ValueError, r'interface_breaking_writes.*off'):
            f.accept(pending, operation='successor-accept', ctx=self.context(False))
        self.assertEqual(writes, len(f.native.writes()))
        f.accept(pending, operation='successor-accept', ctx=self.context())
        record = self.get(DRAFT_KEY)['record']
        self.assertEqual('deprecated', record['state'])
        self.assertEqual(DECISION, record['decision_record'])

    def cut_breaking_predecessor_deprecation(self):
        f = self.fixture
        f.apply(self.revision(), ctx=self.context())
        f.accept(self.get(DRAFT_KEY)['proposed'], operation='accept-breaking', ctx=self.context())
        successor = DRAFT_KEY.removesuffix('.v1') + '.v2'
        f.apply(fixture.payload(key=successor, replaces=DRAFT_KEY, operation_id='successor-propose'))
        proposed = self.get(successor)['proposed']
        operation = 'successor-accept'
        native_type = type(f.native)
        native_call = native_type.__call__

        def cut(native, args):
            if args[:2] == ['comments', 'add'] and len(args) > 3 and args[3].startswith(ir.ENTRY_PREFIX):
                record = ir.parse_entry(args[3])
                if record and record['key'] == DRAFT_KEY and record['state'] == 'deprecated':
                    raise RuntimeError('cut before deprecated revision comment')
            return native_call(native, args)

        with patch.object(native_type, '__call__', cut):
            with self.assertRaisesRegex(RuntimeError, 'cut before deprecated revision'):
                f.accept(proposed, operation=operation, ctx=self.context())
        self.assertEqual('accepted', self.get(successor)['record']['state'])
        self.assertEqual('accepted', self.get(DRAFT_KEY)['record']['state'])
        plan = f.path / '.interface-transitions' / (content_hash({'operation_id': operation}) + '.json')
        pending = json.loads(plan.read_text())
        self.assertEqual('pending', pending['status'])
        self.assertEqual(BREAKING, pending['record']['compatibility'])
        self.assertEqual(DECISION, pending['record']['decision_record'])
        return proposed, operation, plan

    def test_switch_off_refuses_exact_retry_of_pending_breaking_deprecation(self):
        f = self.fixture
        proposed, operation, plan = self.cut_breaking_predecessor_deprecation()
        writes, pending = f.native.writes(), plan.read_bytes()
        with self.assertRaisesRegex(ir.Refusal, r'interface_breaking_writes.*off'):
            f.accept(proposed, operation=operation, ctx=self.context(False))
        self.assertEqual(writes, f.native.writes())
        self.assertEqual(pending, plan.read_bytes())

        f.accept(proposed, operation=operation, ctx=self.context())
        self.assertEqual('deprecated', self.get(DRAFT_KEY)['record']['state'])
        self.assertEqual('complete', json.loads(plan.read_text())['status'])

    def test_switch_off_refuses_operator_recovery_of_pending_breaking_deprecation(self):
        f = self.fixture
        _, operation, plan = self.cut_breaking_predecessor_deprecation()
        writes, pending = f.native.writes(), plan.read_bytes()

        def reconcile(enabled):
            with ir.context(self.context(enabled)):
                return ir.reconcile(f.path, operation, fixture.OPERATOR, 'Finish state-only deprecation',
                                    'complete', f.native, operators=[fixture.OPERATOR])

        with self.assertRaisesRegex(ir.Refusal, r'interface_breaking_writes.*off'):
            reconcile(False)
        self.assertEqual(writes, f.native.writes())
        self.assertEqual(pending, plan.read_bytes())

        self.assertTrue(reconcile(True)['transition_complete'])
        self.assertEqual('deprecated', self.get(DRAFT_KEY)['record']['state'])
        self.assertEqual('complete', json.loads(plan.read_text())['status'])

    def test_breaking_by_decision_label_is_exact_at_revision_and_acceptance(self):
        f = self.fixture
        revision = self.revision()
        row = f.native.row(self.get(DRAFT_KEY)['native_id'])
        valid = ir.entry_record(revision, revision['revision'], 'draft')
        for change in ('Breaking-by-decision', 'BREAKING-BY-DECISION', 'breaking-by-decision '):
            with self.subTest(change=change):
                compatibility = dict(BREAKING, change=change)
                self.assert_refused(dict(revision, compatibility=compatibility), r'compatibility must declare')
                invalid = dict(valid, compatibility=compatibility)
                invalid['sha256'] = content_hash(invalid)
                comment = f.native.add_comment(row['id'], ir.ENTRY_PREFIX + canonical_bytes(invalid).decode())
                writes = len(f.native.writes())
                try:
                    with self.assertRaisesRegex(ValueError, r'malformed|operator repair'):
                        f.accept(invalid, operation='accept-lookalike', ctx=self.context())
                    self.assertEqual(writes, len(f.native.writes()))
                finally:
                    row['comments'].remove(comment)
