import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import admin
import client
import requirement_records as rr
import reserved_comments
from export_requirements import ACCEPTANCE_PREFIX, REVISION_PREFIX, parse_json
from requirements import content_hash


class Native:
    """Stateful native seam: exported rows plus create/comment/update writes.

    `--dry-run` is a read-only preflight: it validates the parent and returns
    without writing, exactly like the pinned bd. `writes()` counts only real
    mutations so a refusal can be checked for zero native writes.
    """

    def __init__(self):
        self.calls = []
        self.rows = []
        self.counter = 0
        self.actor = 'alice'
        self.create_outcome = 'ok'
        self.comment_outcome = 'ok'
        self.update_outcome = 'ok'
        # Fail only on comments whose body starts with this prefix, so a test
        # can drop one write (for example the acceptance evidence) while the
        # others succeed.
        self.fail_comment_prefix = None

    def seed(self, task, title='Seeded record', description='Seeded body', labels=None,
             comments=None, issue_type='task'):
        existing = next((row for row in self.rows if row['id'] == task), None)
        if existing is not None:
            return existing
        row = dict(id=task, title=title, description=description, issue_type=issue_type,
                   status='open', labels=list(labels or []), comments=list(comments or []))
        self.rows.append(row)
        return row

    def row(self, task):
        return next(row for row in self.rows if row['id'] == task)

    def __call__(self, args):
        self.calls.append(list(args))
        if args[0] == 'export':
            return '\n'.join(json.dumps(row) for row in self.rows) + '\n'
        if args[0] == 'create':
            parent = args[args.index('--parent') + 1] if '--parent' in args else None
            known = {row['id'] for row in self.rows}
            if parent is not None and parent not in known:
                raise ValueError('parent not found: ' + parent)
            if '--dry-run' in args:
                return json.dumps({'dry_run': True})
            if self.create_outcome == 'fail-after-preflight':
                raise ValueError('native create failed after preflight')
            if self.create_outcome == 'not-written':
                raise RuntimeError('create not written')
            self.counter += 1
            task = 'req-%d' % self.counter
            labels = args[args.index('--labels') + 1].split(',') if '--labels' in args else []
            row = dict(id=task, title=args[args.index('--title') + 1],
                       description=args[args.index('--description') + 1],
                       issue_type='task', status='open', labels=labels, comments=[])
            if parent is not None:
                row['parent'] = parent
            self.rows.append(row)
            if self.create_outcome == 'lost-response':
                raise RuntimeError('create committed, response lost')
            return json.dumps({'id': task})
        if args[0] == 'comments':
            if args[1] == 'add':
                task, body = args[2], args[3]
                if self.fail_comment_prefix and body.startswith(self.fail_comment_prefix):
                    raise ValueError('native comment failed')
                if self.comment_outcome == 'fail':
                    raise ValueError('native comment failed')
                if self.comment_outcome == 'not-written':
                    raise RuntimeError('comment not written')
                row = self.row(task)
                comment_id = str(len(row['comments']) + 1)
                row['comments'].append(dict(id=comment_id, text=body, author=self.actor,
                                            created_at='2026-09-25T00:00:00Z'))
                if self.comment_outcome == 'lost-response':
                    raise RuntimeError('comment committed, response lost')
                return json.dumps({'id': comment_id})
            return json.dumps(self.row(args[1])['comments'])
        if args[0] == 'update':
            if self.update_outcome == 'fail':
                raise ValueError('native update failed')
            if self.update_outcome == 'not-written':
                raise RuntimeError('update not written')
            row = self.row(args[1])
            if '--add-label' in args:
                label = args[args.index('--add-label') + 1]
                if label not in row['labels']:
                    row['labels'].append(label)
            if '--remove-label' in args:
                label = args[args.index('--remove-label') + 1]
                row['labels'] = [value for value in row['labels'] if value != label]
            return json.dumps({'id': args[1]})
        raise AssertionError('unexpected native command: ' + repr(args))

    def count(self, *prefix):
        return sum(call[:len(prefix)] == list(prefix) for call in self.calls)

    def writes(self, *prefix):
        """Real mutating calls only; `--dry-run` preflights are excluded."""
        prefix = list(prefix)
        result = []
        for call in self.calls:
            if '--dry-run' in call:
                continue
            if not prefix:
                if call[0] in ('create', 'comments', 'update'):
                    result.append(call)
            elif call[:len(prefix)] == prefix:
                result.append(call)
        return result

    def comments(self, task):
        return [c for c in self.row(task)['comments'] if c['text'].startswith(REVISION_PREFIX)]

    def acceptances(self, task):
        """Durable requirement-acceptance-v1 evidence records on one native row."""
        return [parse_json(c['text'][len(ACCEPTANCE_PREFIX):])
                for c in self.row(task)['comments']
                if c['text'].startswith(ACCEPTANCE_PREFIX)]

    def record(self, task, revision):
        for comment in self.comments(task):
            record = parse_json(comment['text'][len(REVISION_PREFIX):])
            if record['revision'] == revision:
                return record
        raise AssertionError('no revision %d on %s' % (revision, task))


class RequirementRecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.native = Native()
        self.native.seed('job-1')

    def apply(self, payload, actor='alice', operator=False):
        return rr.apply_native(copy.deepcopy(payload), actor, self.native, self.project,
                               operator=operator)

    def _without_none(self, payload):
        for name in ('task', 'parent', 'key', 'revision', 'title', 'description', 'acceptance'):
            if name in payload and payload[name] is None:
                payload.pop(name)
        return payload

    def draft(self, **extra):
        payload = dict(schema_version=1, operation_id='op-1', operation='draft',
                       kind='requirement', title='R01: Intent', key='R01',
                       description='Statement of intent.', acceptance_state='draft',
                       parent='job-1')
        payload.update(extra)
        return self._without_none(payload)

    def revise(self, **extra):
        payload = dict(schema_version=1, operation_id='op-2', operation='revise',
                       kind='requirement', task='req-1', title='R01: Intent', key='R01',
                       description='Revised statement.', revision=2,
                       acceptance_state='draft')
        payload.update(extra)
        return self._without_none(payload)

    def acceptance(self, **extra):
        data = {'owners': ['owner-a'], 'approvers': ['owner-a'], 'policy': 'any-owner',
                'decision_id': 'decision-1', 'evidence': 'review-1'}
        data.update(extra)
        return data

    def accept(self, **extra):
        payload = self.revise(operation_id='op-accept', acceptance_state='accepted',
                              description='Accepted statement.', acceptance=self.acceptance())
        payload.update(extra)
        return self._without_none(payload)

    def receipts(self):
        journal = self.project / '.requirement-requests'
        return sorted(journal.glob('*.json')) if journal.is_dir() else []

    # --- draft ---------------------------------------------------------

    def test_draft_creates_record_with_controlled_labels_and_one_comment(self):
        result = self.apply(self.draft())
        self.assertEqual(result['id'], 'req-1')
        self.assertTrue(result['created'])
        self.assertFalse(result['reconciled'])
        labels = set(self.native.row('req-1')['labels'])
        self.assertLessEqual({'requirement', 'requirement:draft'}, labels)
        self.assertEqual(len(self.native.comments('req-1')), 1)
        record = self.native.record('req-1', 1)
        self.assertEqual(record['id'], 'req-1')
        self.assertEqual(record['key'], 'R01')
        self.assertEqual(record['acceptance_state'], 'draft')
        self.assertEqual(record['sha256'], content_hash(record))
        # the posted body is a schema-valid supported revision record
        self.assertEqual(reserved_comments.parse_requirement_record(
            self.native.comments('req-1')[0]['text']), record)
        create = next(call for call in self.native.writes('create'))
        self.assertIn('--no-inherit-labels', create)
        self.assertEqual(create[create.index('--parent') + 1], 'job-1')
        self.assertEqual(create[create.index('--type') + 1], 'task')
        # a dry-run preflight precedes the single real create
        self.assertEqual(self.native.count('create'), 2)
        self.assertEqual(len(self.native.writes('create')), 1)

    def test_draft_retry_is_idempotent(self):
        first = self.apply(self.draft())
        second = self.apply(self.draft())
        self.assertEqual(second['id'], first['id'])
        self.assertTrue(second['reconciled'])
        self.assertFalse(second['created'])
        self.assertEqual(len(self.native.writes('create')), 1)
        self.assertEqual(len(self.native.comments('req-1')), 1)

    def test_draft_selects_typed_existing_record_without_creating(self):
        self.native.seed('req-x', labels=['requirement'])
        result = self.apply(self.draft(operation_id='op-select', task='req-x', parent=None))
        self.assertEqual(result['id'], 'req-x')
        self.assertFalse(result['created'])
        self.assertEqual(self.native.writes('create'), [])
        labels = set(self.native.row('req-x')['labels'])
        self.assertLessEqual({'requirement', 'requirement:draft'}, labels)
        self.assertEqual(self.native.record('req-x', 1)['id'], 'req-x')

    def test_draft_refuses_untyped_ordinary_task_and_epic(self):
        # Reproduces the reviewer probes: bob's ordinary task and an epic job
        # must not be relabelled as requirement/requirement:draft.
        self.native.seed('pp-550', title="bob's ordinary task")
        self.native.seed('pp-q2u', title='epic job', issue_type='epic')
        for task in ('pp-550', 'pp-q2u'):
            with self.subTest(task=task):
                before = list(self.native.writes())
                with self.assertRaisesRegex(ValueError, 'not a requirement/brd-section record'):
                    self.apply(self.draft(operation_id='sel-' + task, task=task, parent=None))
                self.assertEqual(self.native.writes(), before)
                self.assertEqual(self.native.row(task)['labels'], [])
                self.assertEqual(self.native.comments(task), [])

    def test_draft_rejects_unknown_task_and_ambiguous_parent(self):
        with self.assertRaisesRegex(ValueError, 'Unknown requirement record'):
            self.apply(self.draft(task='missing', parent=None))
        with self.assertRaisesRegex(ValueError, 'not both'):
            self.apply(self.draft(task='req-x'))
        with self.assertRaisesRegex(ValueError, 'needs a parent job'):
            self.apply(self.draft(parent=None))

    def test_draft_brd_section_uses_narrative_type_label_without_key(self):
        self.apply(self.draft(operation_id='op-narrative', kind='brd-section', key=None,
                              title='Purpose', description='Narrative section.'))
        labels = set(self.native.row('req-1')['labels'])
        self.assertLessEqual({'brd-section', 'requirement:draft'}, labels)
        self.assertNotIn('key', self.native.record('req-1', 1))
        with self.assertRaisesRegex(ValueError, 'must not carry a requirement key'):
            self.apply(self.draft(operation_id='op-narrative-2', kind='brd-section'))

    def test_draft_requires_draft_acceptance_state_and_revision_one(self):
        with self.assertRaisesRegex(ValueError, 'acceptance_state must be draft'):
            self.apply(self.draft(acceptance_state='accepted'))
        with self.assertRaisesRegex(ValueError, 'revision 1'):
            self.apply(self.draft(revision=2))
        self.assertEqual(self.native.writes('create'), [])

    # --- revise --------------------------------------------------------

    def test_revise_posts_next_revision_and_keeps_draft_state(self):
        self.apply(self.draft())
        result = self.apply(self.revise())
        self.assertEqual(result['revision'], 2)
        labels = set(self.native.row('req-1')['labels'])
        self.assertIn('requirement:draft', labels)
        self.assertNotIn('requirement:accepted', labels)
        self.assertEqual(len(self.native.comments('req-1')), 2)
        self.assertEqual(self.native.record('req-1', 2)['acceptance_state'], 'draft')
        self.assertEqual(len(self.native.writes('create')), 1)

    def test_revise_retry_reconciles_and_bad_revisions_are_refused(self):
        self.apply(self.draft())
        self.apply(self.revise())
        retry = self.apply(self.revise())
        self.assertTrue(retry['reconciled'])
        self.assertEqual(len(self.native.comments('req-1')), 2)
        for payload, message in (
                (self.revise(operation_id='op-gap', revision=4), 'must write revision 3'),
                (self.revise(operation_id='op-back', revision=1, description='Rewritten past'), 'different content'),
                (self.revise(operation_id='op-conflict', revision=2, description='Conflicting two'), 'different content')):
            with self.subTest(payload=payload['operation_id']):
                before = len(self.native.comments('req-1'))
                with self.assertRaisesRegex(ValueError, message):
                    self.apply(payload)
                self.assertEqual(len(self.native.comments('req-1')), before)

    def test_equal_requirement_revision_without_original_receipt_is_not_a_retry(self):
        self.apply(self.draft())
        original = self.revise()
        self.apply(original)
        journal = self.project / rr.JOURNAL
        receipt = journal / (rr.content_hash({'operation_id': original['operation_id']}) + '.json')
        receipt.unlink()
        writes = self.native.writes()
        with self.assertRaisesRegex(ValueError, r'Revision 2 .*already.*alice'):
            self.apply(original)
        self.assertFalse(receipt.exists())
        self.assertEqual(writes, self.native.writes())

    def test_revise_requires_an_existing_revision(self):
        self.native.seed('req-x', labels=['requirement'])
        with self.assertRaisesRegex(ValueError, 'use draft first'):
            self.apply(self.revise(operation_id='op-bare', task='req-x', revision=1))
        self.assertEqual(self.native.comments('req-x'), [])

    def test_revise_requires_task_and_revision(self):
        with self.assertRaisesRegex(ValueError, 'needs the existing requirement task id'):
            self.apply(self.revise(operation_id='op-no-task', task=None))
        with self.assertRaisesRegex(ValueError, 'needs the next revision number'):
            self.apply(self.revise(operation_id='op-no-rev', revision=None))

    def test_revise_refuses_cross_kind_swap(self):
        # Reproduces the reviewer probe: kind=brd-section on a keyed requirement
        # swapped the type label and dropped the key.
        self.apply(self.draft())
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'cross-kind'):
            self.apply(self.revise(operation_id='op-kind', kind='brd-section', key=None,
                                   revision=2))
        self.assertEqual(self.native.writes(), before)
        self.assertLessEqual({'requirement', 'requirement:draft'},
                             set(self.native.row('req-1')['labels']))
        self.assertEqual(self.native.record('req-1', 1)['key'], 'R01')
        self.assertFalse(any(label.startswith('brd-section')
                             for label in self.native.row('req-1')['labels']))

    def test_revise_refuses_key_swap(self):
        self.apply(self.draft())
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'key is bound'):
            self.apply(self.revise(operation_id='op-key', key='R99', revision=2))
        self.assertEqual(self.native.writes(), before)

    def test_requirement_keys_are_unique(self):
        self.apply(self.draft(operation_id='key-1'))
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'keys must be unique'):
            self.apply(self.draft(operation_id='key-2', key='R01'))
        self.assertEqual(self.native.writes(), before)

    # --- contributor drafts only, operator accepts with F3 evidence ----

    def test_contributor_cannot_accept_and_reserves_nothing(self):
        self.apply(self.draft())
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'Contributors may only draft'):
            self.apply(self.accept(), actor='alice')
        self.assertEqual(self.native.writes(), before)
        self.assertEqual(self.native.row('req-1')['labels'].count('requirement:accepted'), 0)

    def test_contributor_cannot_demote_an_accepted_record(self):
        self.apply(self.draft())
        self.apply(self.accept(), operator=True)
        self.assertLessEqual({'requirement', 'requirement:accepted'},
                             set(self.native.row('req-1')['labels']))
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'demote'):
            self.apply(self.revise(operation_id='op-demote', revision=3), actor='mallory')
        self.assertEqual(self.native.writes(), before)
        labels = set(self.native.row('req-1')['labels'])
        self.assertIn('requirement:accepted', labels)
        self.assertNotIn('requirement:draft', labels)

    def test_contributor_draft_with_an_acceptance_object_is_refused(self):
        # kittrial-pth.26 item 4: the contract says a draft must not carry an
        # acceptance object. It is refused before any native read or write, on
        # both the create and the revise path.
        self.native.seed('job-1')
        with self.assertRaisesRegex(ValueError, 'must not carry an acceptance object'):
            self.apply(self.draft(acceptance=self.acceptance()))
        # Nothing at all was attempted: no export, no create, no receipt.
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.receipts(), [])
        self.apply(self.draft())
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'must not carry an acceptance object'):
            self.apply(self.revise(operation_id='op-four', acceptance=self.acceptance()))
        self.assertEqual(self.native.writes(), before)
        self.assertEqual(self.native.acceptances('req-1'), [])
        self.assertEqual(len(self.receipts()), 1)

    def test_trusted_team_revise_is_documented_and_allows_any_contributor(self):
        # The review asked to document the trusted-team model explicitly (the
        # alternative was binding revise to the record owner). Any contributor
        # actor may revise any draft; the actor string is an attribution.
        self.apply(self.draft(), actor='alice')
        result = self.apply(self.revise(operation_id='op-bob'), actor='bob')
        self.assertEqual(result['revision'], 2)
        self.assertFalse(result['created'])
        docs = Path(__file__).resolve().parents[1] / 'docs'
        integration = (docs / 'REQUIREMENTS_INTEGRATION.md').read_text(encoding='utf-8')
        guide = (docs / 'WORKER_GUIDE.md').read_text(encoding='utf-8')
        self.assertIn('trusted-team', integration.lower())
        self.assertIn('trusted-team', guide.lower())

    def test_operator_accepts_with_f3_evidence(self):
        self.apply(self.draft())
        result = self.apply(self.accept(), operator=True)
        self.assertEqual(result['revision'], 2)
        self.assertEqual(result['acceptance_state'], 'accepted')
        labels = set(self.native.row('req-1')['labels'])
        self.assertIn('requirement:accepted', labels)
        self.assertNotIn('requirement:draft', labels)
        record = self.native.record('req-1', 2)
        self.assertEqual(record['acceptance_state'], 'accepted')
        self.assertEqual(result['acceptance']['record_sha256'], record['sha256'])
        self.assertEqual(result['acceptance']['owners'], ['owner-a'])
        # the F3 decision is durable on the record, bound to the revision hash
        evidence = self.native.acceptances('req-1')
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['source'], 'requirement-apply')
        self.assertEqual(evidence[0]['revision'], 2)
        self.assertEqual(evidence[0]['record_sha256'], record['sha256'])
        self.assertEqual(evidence[0]['decision']['decision_id'], 'decision-1')
        self.assertEqual(evidence[0]['operator'], 'alice')

    def test_operator_accepts_first_revision_on_new_record_and_retries(self):
        payload = self.draft(operation_id='op-accepted-first', acceptance_state='accepted',
                             acceptance=self.acceptance())
        result = self.apply(payload, operator=True)
        record = self.native.record(result['id'], 1)
        self.assertEqual(record['acceptance_state'], 'accepted')
        self.assertEqual(record['sha256'], content_hash(record))
        self.assertEqual(record['sha256'], rr.requirement_record(payload, result['id'], 1)['sha256'])
        self.assertEqual(result['acceptance']['record_sha256'], record['sha256'])
        self.assertIn('requirement:accepted', self.native.row(result['id'])['labels'])
        self.assertEqual(len(self.native.acceptances(result['id'])), 1)
        writes = list(self.native.writes())
        self.assertTrue(self.apply(payload, operator=True)['reconciled'])
        self.assertEqual(self.native.writes(), writes)
        self.assertEqual(self.native.record(result['id'], 1), record)

        subsequent = self.revise(task=result['id'], operation_id='op-accepted-second',
                                 acceptance_state='accepted', acceptance=self.acceptance(
                                     decision_id='decision-2'))
        self.assertEqual(self.apply(subsequent, operator=True)['revision'], 2)
        self.assertEqual(self.native.record(result['id'], 2)['acceptance_state'], 'accepted')

    def test_operator_accepts_first_revision_on_revisionless_existing_task(self):
        for task, labels in [('req-untyped', []), ('req-typed', ['requirement', 'requirement:draft'])]:
            with self.subTest(task=task):
                self.native.seed(task, labels=labels)
                payload = self.draft(operation_id='op-' + task, task=task, parent=None,
                                     key='R-' + task, acceptance_state='accepted',
                                     acceptance=self.acceptance(decision_id='decision-' + task))
                result = self.apply(payload, operator=True)
                self.assertFalse(result['created'])
                self.assertEqual(self.native.record(task, 1)['sha256'],
                                 rr.requirement_record(payload, task, 1)['sha256'])
                self.assertIn('requirement:accepted', self.native.row(task)['labels'])
                self.assertEqual(len(self.native.acceptances(task)), 1)

    def test_accepted_first_revision_refusals_make_no_native_write(self):
        accepted = self.draft(operation_id='op-accepted-refused', acceptance_state='accepted',
                              acceptance=self.acceptance())
        with self.assertRaisesRegex(ValueError, 'acceptance_state must be draft'):
            self.apply(accepted)
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.receipts(), [])
        accepted.pop('acceptance')
        with self.assertRaisesRegex(ValueError, 'F3 acceptance evidence'):
            self.apply(accepted, operator=True)
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.receipts(), [])
        accepted['acceptance'] = self.acceptance(owners=[])
        with self.assertRaisesRegex(ValueError, 'invalid acceptance evidence'):
            self.apply(accepted, operator=True)
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.receipts(), [])

    def test_operator_cannot_replace_an_existing_first_revision(self):
        first = self.draft(operation_id='op-first', acceptance_state='accepted',
                           acceptance=self.acceptance())
        result = self.apply(first, operator=True)
        conflicting = self.draft(operation_id='op-other-first', task=result['id'],
                                 parent=None, title='Different first revision',
                                 acceptance_state='accepted',
                                 acceptance=self.acceptance(decision_id='decision-2'))
        writes = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'different content'):
            self.apply(conflicting, operator=True)
        self.assertEqual(self.native.writes(), writes)

    def test_accepted_first_revision_evidence_precedes_label_and_revision(self):
        payload = self.draft(operation_id='op-accepted-order', acceptance_state='accepted',
                             acceptance=self.acceptance())
        self.native.fail_comment_prefix = ACCEPTANCE_PREFIX
        with self.assertRaisesRegex(ValueError, 'acceptance evidence'):
            self.apply(payload, operator=True)
        row = self.native.row('req-1')
        self.assertIn('requirement:draft', row['labels'])
        self.assertNotIn('requirement:accepted', row['labels'])
        self.assertEqual(self.native.comments('req-1'), [])
        self.native.fail_comment_prefix = None
        self.assertTrue(self.apply(payload, operator=True)['reconciled'])
        writes = self.native.writes()
        evidence_index = next(i for i, call in enumerate(writes)
                              if call[:2] == ['comments', 'add'] and call[3].startswith(ACCEPTANCE_PREFIX))
        revision_index = next(i for i, call in enumerate(writes)
                              if call[:2] == ['comments', 'add'] and call[3].startswith(REVISION_PREFIX))
        label_index = next(i for i, call in enumerate(writes)
                           if call[:2] == ['update', 'req-1'] and '--add-label' in call
                           and call[call.index('--add-label') + 1] == 'requirement:accepted')
        self.assertLess(evidence_index, revision_index)
        self.assertLess(revision_index, label_index)

    def test_operator_accept_without_evidence_is_refused(self):
        self.apply(self.draft())
        before = list(self.native.writes())
        payload = self.revise(operation_id='op-no-evidence', revision=2,
                              acceptance_state='accepted')
        with self.assertRaisesRegex(ValueError, 'F3 acceptance evidence'):
            self.apply(payload, operator=True)
        self.assertEqual(self.native.writes(), before)

    def test_operator_accept_rejects_incomplete_evidence(self):
        self.apply(self.draft())
        before = list(self.native.writes())
        payload = self.accept(operation_id='op-bad-evidence',
                              acceptance=self.acceptance(owners=[]))
        with self.assertRaisesRegex(ValueError, 'invalid acceptance evidence'):
            self.apply(payload, operator=True)
        self.assertEqual(self.native.writes(), before)

    # --- durable acceptance evidence (kittrial-pth.26 item 3) -----------

    def test_acceptance_evidence_retry_adds_no_second_record(self):
        self.apply(self.draft())
        first = self.apply(self.accept(), operator=True)
        # revision 1 (draft), revision 2 (accepted) and one acceptance record
        self.assertEqual(len(self.native.comments('req-1')), 2)
        self.assertEqual(len(self.native.acceptances('req-1')), 1)
        before = len(self.native.writes('comments', 'add'))
        second = self.apply(self.accept(), operator=True)
        self.assertEqual(second['id'], first['id'])
        self.assertTrue(second['reconciled'])
        self.assertEqual(len(self.native.writes('comments', 'add')), before)
        self.assertEqual(len(self.native.acceptances('req-1')), 1)
        self.assertEqual(len(self.native.comments('req-1')), 2)

    def test_conflicting_acceptance_decision_for_one_revision_is_refused(self):
        self.apply(self.draft())
        self.apply(self.accept(), operator=True)
        before = list(self.native.writes())
        other = self.accept(operation_id='op-accept-other',
                            acceptance=self.acceptance(decision_id='dec-2'))
        with self.assertRaisesRegex(ValueError, 'different acceptance evidence'):
            self.apply(other, operator=True)
        self.assertEqual(self.native.writes(), before)
        self.assertEqual(len(self.native.acceptances('req-1')), 1)

    def test_acceptance_evidence_precedes_the_accepted_revision_and_label(self):
        # kittrial-pth.26 rev3 item p3-ordering: the evidence must be written
        # BEFORE both the accepted revision comment and the accepted state
        # label, so a failed evidence write can never leave a record that reads
        # as accepted with no acceptance-v1 record.
        self.apply(self.draft())
        self.native.fail_comment_prefix = ACCEPTANCE_PREFIX
        with self.assertRaisesRegex(ValueError, 'acceptance evidence'):
            self.apply(self.accept(), operator=True)
        labels = set(self.native.row('req-1')['labels'])
        self.assertIn('requirement:draft', labels)
        self.assertNotIn('requirement:accepted', labels)
        self.assertEqual(self.native.acceptances('req-1'), [])
        revisions = [parse_json(c['text'][len(REVISION_PREFIX):])
                     for c in self.native.comments('req-1')]
        self.assertEqual([record['revision'] for record in revisions], [1])
        # Retry heals: the evidence is written first, then the accepted revision
        # comment, and only then the label.
        self.native.fail_comment_prefix = None
        result = self.apply(self.accept(), operator=True)
        self.assertEqual(result['acceptance_state'], 'accepted')
        kinds = []
        for call in self.native.calls:
            if call[:2] != ['comments', 'add']:
                continue
            body = call[3]
            kinds.append('evidence' if body.startswith(ACCEPTANCE_PREFIX)
                         else 'revision' if body.startswith(REVISION_PREFIX)
                         else 'other')
        self.assertEqual(kinds, ['revision', 'evidence', 'evidence', 'revision'])
        self.assertEqual(len(self.native.acceptances('req-1')), 1)

    def test_acceptance_evidence_is_not_a_manifest_hash_and_rebinds_for_publication(self):
        self.apply(self.draft())
        result = self.apply(self.accept(), operator=True)
        record = self.native.record('req-1', 2)
        bound = result['acceptance']
        # The stored name matches what is actually bound: the accepted revision,
        # not a publication manifest that does not exist yet.
        self.assertEqual(bound['record_sha256'], record['sha256'])
        self.assertNotIn('manifest_sha256', bound)
        manifest = {'schema_version': 1, 'baseline': 'trial', 'state': 'accepted',
                    'canonical_project': 'example', 'job': 'job-1',
                    'authority': 'owner-a',
                    'hash_convention': 'sha256-canonical-json-v1',
                    'narrative': [], 'requirements': [record]}
        manifest['sha256'] = content_hash(manifest)
        rebound = rr.publication_acceptance(bound, manifest)
        self.assertEqual(rebound['manifest_sha256'], manifest['sha256'])
        self.assertNotIn('record_sha256', rebound)
        from requirements import validate_manifest
        validate_manifest(manifest, rebound)
        # A manifest that does not contain the accepted revision is refused.
        changed = {name: value for name, value in record.items() if name != 'sha256'}
        changed['description'] = 'A different accepted statement.'
        changed['sha256'] = content_hash(changed)
        other = dict(manifest, requirements=[changed])
        other['sha256'] = content_hash(other)
        with self.assertRaisesRegex(ValueError, 'exactly one record matching'):
            rr.publication_acceptance(bound, other)

    def test_durable_acceptance_record_is_validated_on_read(self):
        # A tampered or forged acceptance comment on the record fails closed
        # before the next operation can act on it.
        self.apply(self.draft())
        self.apply(self.accept(), operator=True)
        row = self.native.row('req-1')
        row['comments'].append({'id': 'x', 'text': ACCEPTANCE_PREFIX + '{"forged":1}',
                                'author': 'mallory'})
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'malformed requirement acceptance comment'):
            self.apply(self.revise(operation_id='op-after-tamper', revision=3,
                                   acceptance=self.acceptance(decision_id='dec-3')),
                       operator=True)
        self.assertEqual(self.native.writes(), before)

    def test_journal_receipts_pass_their_own_backup_validation(self):
        self.apply(self.draft())
        self.apply(self.accept(), operator=True)
        receipts = self.receipts()
        self.assertEqual(len(receipts), 2)
        for path in receipts:
            rr.validate_receipt(json.loads(path.read_text(encoding='utf-8')))
        bad = json.loads(receipts[-1].read_text(encoding='utf-8'))
        bad['status'] = 'not-a-status'
        with self.assertRaises(ValueError):
            rr.validate_receipt(bad)
        with self.assertRaises(ValueError):
            rr.validate_receipt(bad, backfill=True)

    def test_operator_demotion_also_requires_evidence(self):
        self.apply(self.draft())
        self.apply(self.accept(), operator=True)
        with self.assertRaisesRegex(ValueError, 'F3 acceptance evidence'):
            self.apply(self.revise(operation_id='op-demote-1', revision=3), operator=True)
        result = self.apply(self.revise(operation_id='op-demote-2', revision=3,
                                        acceptance=self.acceptance()), operator=True)
        self.assertEqual(result['acceptance_state'], 'draft')
        self.assertIn('requirement:draft', self.native.row('req-1')['labels'])

    # --- controlled labels and refused fields --------------------------

    def test_arbitrary_labels_are_refused_before_any_native_write(self):
        payloads = (self.draft(labels=['review-ready']),
                    self.draft(add_labels=['requirement:evil']),
                    self.draft(labels=[]))
        for payload in payloads:
            with self.subTest(payload=sorted(payload)):
                with self.assertRaisesRegex(ValueError, 'arbitrary label'):
                    self.apply(payload)
        with self.assertRaisesRegex(ValueError, 'arbitrary label'):
            rr.backfill(dict(schema_version=1, operation_id='bf-labels', labels=['x'],
                             records=[dict(task='req-1', kind='requirement', acceptance_state='draft')]),
                        'operator', self.native, self.project)
        with self.assertRaisesRegex(ValueError, 'kind must be one of'):
            self.apply(self.draft(kind='requirement:evil'))
        self.assertEqual(self.native.calls, [])

    def test_arbitrary_state_label_is_replaced_not_trusted(self):
        self.native.seed('req-x', labels=['requirement', 'requirement:accepted', 'triage'])
        # A contributor may not demote an accepted record; the operator path
        # replaces a stale accepted label only with evidence.
        with self.assertRaisesRegex(ValueError, 'demote'):
            self.apply(self.draft(operation_id='op-flip', task='req-x', parent=None))
        self.assertEqual(set(self.native.row('req-x')['labels']),
                         {'requirement', 'requirement:accepted', 'triage'})
        self.apply(self.draft(operation_id='op-flip-op', task='req-x', parent=None,
                              acceptance=self.acceptance()), operator=True)
        labels = set(self.native.row('req-x')['labels'])
        self.assertIn('requirement:draft', labels)
        self.assertNotIn('requirement:accepted', labels)
        # unrelated labels are left alone: the operation only manages controlled ones
        self.assertIn('triage', labels)

    def test_decided_by_is_refused_with_the_proposal_pointer(self):
        with self.assertRaisesRegex(ValueError, 'kittrial-pth.25'):
            self.apply(self.draft(decided_by=[dict(kind='decision', id='d-1')]))
        self.assertEqual(self.native.calls, [])

    # --- idempotency and uncertain outcomes ----------------------------

    def test_operation_id_reuse_with_different_content_is_refused(self):
        self.apply(self.draft())
        with self.assertRaisesRegex(ValueError, 'different content'):
            self.apply(self.draft(description='A different statement.'))
        self.assertEqual(len(self.native.writes('create')), 1)

    def test_lost_create_response_reconciles_without_duplicate(self):
        self.native.seed('job-1')
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            self.apply(self.draft())
        self.native.create_outcome = 'ok'
        result = self.apply(self.draft())
        self.assertTrue(result['reconciled'])
        self.assertEqual(len(self.native.writes('create')), 1)
        self.assertEqual(len(self.native.rows), 2)  # job-1 + req-1
        self.assertEqual(len(self.native.comments('req-1')), 1)

    def test_lost_create_without_native_record_fails_closed(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(self.draft())
        self.native.create_outcome = 'ok'
        with self.assertRaisesRegex(ValueError, 'outcome uncertain'):
            self.apply(self.draft())
        self.assertEqual(len(self.native.writes('create')), 1)
        self.assertEqual([row['id'] for row in self.native.rows], ['job-1'])

    def test_lost_comment_response_reconciles_without_duplicate(self):
        self.apply(self.draft())
        self.native.comment_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            self.apply(self.revise())
        self.native.comment_outcome = 'ok'
        result = self.apply(self.revise())
        self.assertTrue(result['reconciled'])
        self.assertEqual(len(self.native.comments('req-1')), 2)

    def test_malformed_existing_revision_comment_fails_closed(self):
        self.native.seed('req-x', labels=['requirement', 'requirement:draft'],
                         comments=[dict(id='bad', text=REVISION_PREFIX + '{not json',
                                        author='other', created_at='2026-09-25T00:00:00Z')])
        with self.assertRaisesRegex(ValueError, 'malformed requirement revision comment'):
            self.apply(self.draft(operation_id='op-bad', task='req-x', parent=None))
        self.assertEqual(self.native.writes('comments', 'add'), [])

    def test_foreign_revision_comment_fails_closed(self):
        record = dict(id='req-other', title='t', description='d', revision=1,
                      acceptance_state='draft', key='R9')
        record['sha256'] = content_hash(record)
        from export_requirements import revision_comment
        self.native.seed('req-x', labels=['requirement'],
                         comments=[dict(id='foreign', text=revision_comment(record),
                                        author='other', created_at='2026-09-25T00:00:00Z')])
        with self.assertRaisesRegex(ValueError, 'belongs to another record'):
            self.apply(self.draft(operation_id='op-foreign', task='req-x', parent=None))

    # --- burned operation IDs ------------------------------------------

    def test_bad_parent_reserves_nothing_and_corrected_retry_succeeds(self):
        self.native.seed('job-1')
        with self.assertRaisesRegex(ValueError, 'parent not found'):
            self.apply(self.draft(parent='pp-nope'))
        self.assertEqual(self.native.writes(), [])
        self.assertEqual(self.receipts(), [])
        result = self.apply(self.draft(parent='job-1'))
        self.assertEqual(result['id'], 'req-1')
        self.assertEqual(len(self.native.writes('create')), 1)

    def test_refused_revise_reserves_nothing_and_corrected_retry_succeeds(self):
        self.apply(self.draft())
        with self.assertRaisesRegex(ValueError, 'must write revision 2'):
            self.apply(self.revise(operation_id='op-badrev', revision=99))
        self.assertEqual(len(self.receipts()), 1)  # only the completed op-1
        result = self.apply(self.revise(operation_id='op-badrev', revision=2))
        self.assertEqual(result['revision'], 2)

    def test_uncertain_create_leaves_pending_that_reconcile_completes(self):
        self.native.seed('job-1')
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            self.apply(self.draft())
        receipts = self.receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(json.loads(receipts[0].read_text())['status'], 'pending')
        result = rr.reconcile(self.project, 'op-1', 'operator', 'confirmed native record',
                              'complete', self.native, issue_id='req-1')
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['issue']['id'], 'req-1')
        self.assertEqual(json.loads(receipts[0].read_text())['status'], 'complete')

    def test_uncertain_create_without_record_reconcile_releases_and_retry_succeeds(self):
        self.native.seed('job-1')
        self.native.create_outcome = 'fail-after-preflight'
        with self.assertRaisesRegex(ValueError, 'outcome is uncertain'):
            self.apply(self.draft())
        self.assertEqual([row['id'] for row in self.native.rows], ['job-1'])
        result = rr.reconcile(self.project, 'op-1', 'operator', 'no record created',
                              'released', self.native)
        self.assertEqual(result['status'], 'released')
        self.native.create_outcome = 'ok'
        result = self.apply(self.draft())
        self.assertEqual(result['id'], 'req-1')

    def test_reconcile_is_idempotent(self):
        self.native.seed('job-1')
        self.native.create_outcome = 'fail-after-preflight'
        with self.assertRaises(ValueError):
            self.apply(self.draft())
        first = rr.reconcile(self.project, 'op-1', 'operator', 'no record', 'released',
                             self.native)
        second = rr.reconcile(self.project, 'op-1', 'operator', 'no record', 'released',
                              self.native)
        self.assertTrue(first['reconciled'])
        self.assertTrue(second['already'])

    def test_requirement_journal_symlink_is_refused(self):
        target = self.project / 'real-journal'
        target.mkdir()
        link = self.project / '.requirement-requests'
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlink creation not permitted in this environment')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.apply(self.draft())
        self.assertEqual(self.native.calls, [])

    # --- operator backfill ---------------------------------------------

    def backfill(self, **extra):
        payload = dict(schema_version=1, operation_id='bf-1', records=[
            dict(task='req-1', kind='requirement', acceptance_state='draft'),
            dict(task='req-2', kind='brd-section', acceptance_state='accepted',
                 evidence='review-2')])
        payload.update(extra)
        return payload

    def test_backfill_applies_only_controlled_labels_and_is_idempotent(self):
        self.native.seed('req-1')
        self.native.seed('req-2')
        result = rr.backfill(self.backfill(), 'operator', self.native, self.project)
        self.assertTrue(result['changed'])
        self.assertFalse(result['reconciled'])
        self.assertEqual(set(self.native.row('req-1')['labels']), {'requirement', 'requirement:draft'})
        self.assertEqual(set(self.native.row('req-2')['labels']), {'brd-section', 'requirement:accepted'})
        # backfill never posts a revision comment; accepting a record does post
        # the durable acceptance evidence record (kittrial-pth.26 item 3) and it
        # is idempotent on retry.
        self.assertEqual(self.native.comments('req-1'), [])
        evidence = self.native.acceptances('req-2')
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['source'], 'requirement-backfill')
        self.assertEqual(evidence[0]['evidence'], 'review-2')
        self.assertIsNone(evidence[0]['revision'])
        updates = len(self.native.writes('update'))
        retry = rr.backfill(self.backfill(), 'operator', self.native, self.project)
        self.assertFalse(retry['changed'])
        self.assertTrue(retry['reconciled'])
        self.assertEqual(len(self.native.writes('update')), updates)
        self.assertEqual(len(self.native.acceptances('req-2')), 1)

    def test_backfill_writes_second_evidence_when_the_first_author_is_removed(self):
        # kittrial-5bb.92 review item 2: the backfill reads the acceptance ledger through
        # the live operator filter, so evidence whose author was removed no longer counts
        # as prior and the backfill writes its own second evidence comment; re-adding the
        # first author leaves both records live.
        self.native.seed('req-1')
        self.native.seed('req-2')
        self.native.actor = 'removed-op'
        rr.backfill(self.backfill(), 'removed-op', self.native, self.project,
                    operators=['removed-op', 'operator'])
        self.assertEqual([item['operator'] for item in self.native.acceptances('req-2')],
                         ['removed-op'])
        self.native.actor = 'operator'
        rr.backfill(self.backfill(operation_id='bf-2'), 'operator', self.native, self.project,
                    operators=['operator'])
        self.assertEqual([item['operator'] for item in self.native.acceptances('req-2')],
                         ['removed-op', 'operator'])

    def test_backfill_refuses_unknown_records_and_arbitrary_labels_before_writing(self):
        self.native.seed('req-1')
        with self.assertRaisesRegex(ValueError, 'Unknown requirement record'):
            rr.backfill(self.backfill(operation_id='bf-unknown', records=[
                dict(task='req-1', kind='requirement', acceptance_state='draft'),
                dict(task='missing', kind='requirement', acceptance_state='draft')]),
                'operator', self.native, self.project)
        self.assertEqual(self.native.writes('update'), [])
        with self.assertRaisesRegex(ValueError, 'arbitrary label'):
            rr.backfill(self.backfill(operation_id='bf-bad', records=[
                dict(task='req-1', kind='requirement', acceptance_state='draft', labels=['x'])]),
                'operator', self.native, self.project)
        with self.assertRaisesRegex(ValueError, 'repeats record'):
            rr.backfill(self.backfill(operation_id='bf-dup', records=[
                dict(task='req-1', kind='requirement', acceptance_state='accepted',
                     evidence='e1'),
                dict(task='req-1', kind='requirement', acceptance_state='accepted',
                     evidence='e2')]),
                'operator', self.native, self.project)
        self.assertEqual(self.native.writes('update'), [])

    def test_backfill_accepted_requires_evidence(self):
        self.native.seed('req-1')
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'evidence field'):
            rr.backfill(self.backfill(operation_id='bf-noev', records=[
                dict(task='req-1', kind='requirement', acceptance_state='accepted')]),
                'operator', self.native, self.project)
        self.assertEqual(self.native.writes(), before)
        # evidence on a draft entry is a caller error too
        with self.assertRaisesRegex(ValueError, 'applies only to an accepted record'):
            rr.backfill(self.backfill(operation_id='bf-draftev', records=[
                dict(task='req-1', kind='requirement', acceptance_state='draft',
                     evidence='e')]),
                'operator', self.native, self.project)
        self.assertEqual(self.native.writes(), before)

    def test_backfill_to_accepted_is_refused_when_latest_revision_is_draft(self):
        # kittrial-pth.26 rev3 item p3-ordering: the revision ledger stays
        # authoritative, so backfill must not relabel a draft-latest record
        # accepted behind it.
        self.apply(self.draft())
        before = list(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'latest revision comment is'):
            rr.backfill(dict(schema_version=1, operation_id='bf-draft-latest', records=[
                dict(task='req-1', kind='requirement', acceptance_state='accepted',
                     evidence='legacy-evidence')]),
                'operator', self.native, self.project)
        self.assertEqual(self.native.writes(), before)
        self.assertEqual(self.native.acceptances('req-1'), [])
        self.assertIn('requirement:draft', self.native.row('req-1')['labels'])
        # Once the latest revision is accepted, an accepted backfill no longer
        # contradicts the ledger and is allowed (it is a no-op here).
        self.apply(self.accept(), operator=True)
        result = rr.backfill(dict(schema_version=1, operation_id='bf-accepted-latest',
                                  records=[dict(task='req-1', kind='requirement',
                                                acceptance_state='accepted',
                                                evidence='legacy-evidence')]),
                             'operator', self.native, self.project)
        self.assertEqual(result['records'][0]['added'], [])
        # The stronger requirement-apply evidence for that revision is kept.
        self.assertEqual(len(self.native.acceptances('req-1')), 1)

    # --- CLI and routing ------------------------------------------------

    def test_cli_payload_builder_uses_the_subcommand_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'payload.json'
            path.write_text(json.dumps({'title': 'R01'}), encoding='utf-8')
            self.assertEqual(rr._cli_payload(path, 'revise')['operation'], 'revise')
            path.write_text(json.dumps({'operation': 'draft'}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'must not set operation'):
                rr._cli_payload(path, 'draft')

    def test_client_routes_the_requirement_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'client.json'
            config.write_text(json.dumps({'transport': 'ssh', 'host': 'h',
                                          'endpoint': '/e.py', 'root': '/r'}), encoding='utf-8')
            captured = {}

            def fake_request(client_config, project, actor, args, action='bd', path=None):
                captured.update(action=action, args=args, project=project, actor=actor)
                return {'stdout': '{}', 'stderr': '', 'returncode': 0}

            argv = ['client.py', '--config', str(config), '--project', 'p', '--actor', 'alice',
                    '--', 'requirement', 'draft', '--file', 'record.json']
            with patch.object(client, 'request', side_effect=fake_request), \
                    patch.object(sys, 'argv', argv):
                self.assertEqual(client.main(), 0)
            self.assertEqual(captured['action'], 'requirement')
            self.assertEqual(captured['args'], ['draft', '--file', 'record.json'])

    def _stub_fcntl_for_endpoint(self):
        """kittrial-ntgu: let this test import endpoint where fcntl is missing, and leave nothing behind.

        The stub is used only when a real `import fcntl` fails. Afterwards sys.modules has its old fcntl entry (or
        none), and endpoint is dropped if this test imported it, so a later test sees the host as it is.
        """
        if 'endpoint' not in sys.modules:
            self.addCleanup(sys.modules.pop, 'endpoint', None)
        try:
            import fcntl  # noqa: F401
        except ImportError:
            stub = types.ModuleType('fcntl')
            stub.LOCK_EX = 1
            stub.flock = lambda *a, **k: None
            modules = patch.dict(sys.modules, {'fcntl': stub})
            modules.start()
            self.addCleanup(modules.stop)

    def test_endpoint_dispatches_the_requirement_action_as_a_contributor(self):
        self._stub_fcntl_for_endpoint()
        import endpoint
        seen = {}

        def fake_apply(payload, actor, run, project, operator=False):
            seen.update(payload=payload, actor=actor, project=str(project), operator=operator)
            return {'id': 'req-1'}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'projects' / 'p'
            (project / '.beads').mkdir(parents=True)
            (project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            # A server always has its configuration file; a guarded write reads it first (kittrial-5bb.156).
            (root / 'deployment.private.json').write_text('{"password": "not-used"}', encoding='utf-8')
            payload = self.draft()
            with patch.object(endpoint, 'project_dir', return_value=project), \
                    patch.object(endpoint, 'environment', return_value={}), \
                    patch.object(rr, 'apply_native', side_effect=fake_apply):
                answer = endpoint.execute(root, {'project': 'p', 'actor': 'alice',
                                                 'action': 'requirement',
                                                 'args': [json.dumps(payload)]})
        self.assertEqual(answer['returncode'], 0)
        self.assertEqual(json.loads(answer['stdout']), {'id': 'req-1'})
        self.assertEqual(seen['payload']['operation'], 'draft')
        self.assertEqual(seen['actor'], 'alice')
        self.assertFalse(seen['operator'])

    def test_ssh_fresh_ids_cannot_claim_requirement_draft_or_revision(self):
        self._stub_fcntl_for_endpoint()
        import endpoint
        root = self.project / 'deployment'
        root.mkdir()
        (root / 'deployment.private.json').write_text('{"password":"not-used"}', encoding='utf-8')
        (self.project / '.beads').mkdir()
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

        def run(argv, env, timeout=None):
            self.native.actor = argv[0]
            return types.SimpleNamespace(returncode=0, stdout=self.native(argv[1:]), stderr='')

        def send(payload, actor='alice'):
            with patch.object(endpoint, 'project_dir', return_value=self.project), \
                    patch.object(endpoint, 'environment', return_value={}), \
                    patch.object(endpoint.native, 'argv', side_effect=lambda root, path, who, args: [who, *args]), \
                    patch.object(endpoint.native, 'run', side_effect=run):
                reply = endpoint.execute(root, {'project': 'p', 'actor': actor, 'action': 'requirement',
                                                'args': [json.dumps(payload)]})
            self.assertEqual(0, reply['returncode'], reply)
            return json.loads(reply['stdout'])

        draft = self.draft()
        task = send(draft)['id']
        journal = self.project / rr.JOURNAL
        revised = self.revise(task=task)
        for revision, original, fresh in (
            (1, draft, self.draft(task=task, parent=None, operation_id='draft-fresh')),
            (2, revised, dict(revised, operation_id='revise-fresh')),
        ):
            with self.subTest(revision=revision):
                if revision == 2:
                    self.assertEqual(2, send(original)['revision'])
                self.assertTrue(send(original)['reconciled'])
                original_receipts = {p.name: p.read_bytes() for p in journal.glob('*.json')}
                writes = self.native.writes()
                with self.assertRaisesRegex(ValueError, rf'Revision {revision} .*already.*alice'):
                    send(fresh, actor='bob')
                self.assertEqual(writes, self.native.writes())
                self.assertEqual(original_receipts, {p.name: p.read_bytes() for p in journal.glob('*.json')})
        self.assertEqual(3, send(dict(revised, revision=3, operation_id='revise-next'))['revision'])


class EndpointStubLeakTests(unittest.TestCase):
    """kittrial-ntgu: the two tests above that import endpoint leave sys.modules as they found it.

    tests/run_ci.py runs every module in one process, so a stub fcntl left behind makes later tests on Windows run
    against a lock that locks nothing, where they should skip.
    """
    TESTS = ('test_endpoint_dispatches_the_requirement_action_as_a_contributor',
             'test_ssh_fresh_ids_cannot_claim_requirement_draft_or_revision')

    def check_nothing_leaks(self, name):
        absent = 'not in sys.modules'
        before = {module: sys.modules.get(module, absent) for module in ('fcntl', 'endpoint')}
        result = unittest.TestResult()
        RequirementRecordTests(name).run(result)
        for module, state in before.items():
            self.assertIs(state, sys.modules.get(module, absent), module + ' leaked out of ' + name)
        self.assertEqual((1, [], [], []), (result.testsRun, result.errors, result.failures, result.skipped))

    def test_fcntl_and_endpoint_are_back_to_their_state_before_the_test(self):
        for name in self.TESTS:
            for blocked in (False, True):
                with self.subTest(test=name, fcntl_blocked=blocked), patch.dict(sys.modules):
                    for module in ('fcntl', 'endpoint'):
                        sys.modules.pop(module, None)
                    if blocked:
                        sys.modules['fcntl'] = None
                    else:
                        with contextlib.suppress(ImportError):
                            import fcntl  # noqa: F401  (a real fcntl is loaded before the test, so it is no leak)
                    self.check_nothing_leaks(name)

    def test_an_endpoint_that_was_already_imported_is_kept(self):
        for name in self.TESTS:
            with self.subTest(test=name), patch.dict(sys.modules):
                sys.modules.pop('endpoint', None)
                with patch.dict(sys.modules, {'fcntl': types.SimpleNamespace(LOCK_EX=1, flock=lambda *a, **k: None)}):
                    import endpoint
                sys.modules.update(fcntl=None, endpoint=endpoint)
                self.check_nothing_leaks(name)

    def test_a_real_fcntl_is_never_replaced_by_the_stub(self):
        with patch.dict(sys.modules):
            sys.modules.pop('endpoint', None)
            real = sys.modules['fcntl'] = types.ModuleType('fcntl')
            case = RequirementRecordTests(self.TESTS[0])
            case._stub_fcntl_for_endpoint()
            during = sys.modules['fcntl']
            case.doCleanups()
        self.assertIs(real, during, 'the stub replaced a real fcntl')


class RequirementOperatorAllowlistTests(unittest.TestCase):
    """kittrial-5bb.65: the operator CLI routes check the deployment allowlist.

    `admin.py requirement-apply`/`requirement-backfill` must read the same
    `deployment.private.json` operators list `void-record` enforces (with the
    strict environment-vs-file refusal) and refuse an unlisted `--actor` before
    any write. A listed actor still succeeds.
    """

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        project = self.root / 'projects' / 'trial'
        project.mkdir(parents=True)
        (project / '.beads').mkdir()
        (project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.project = project
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'password': 'x', 'unit': 'none', 'operators': ['operator']}), encoding='utf-8')
        self.native = Native()
        self.native.actor = 'operator'
        self.native.seed('job-1')
        self.native.seed('req-1')
        env = patch.dict(os.environ, {'ORCHESTRA_OPERATORS': ''})
        env.start()
        self.addCleanup(env.stop)
        self.flock = Mock()
        self.patcher = patch.dict(sys.modules,
                                  {'fcntl': types.SimpleNamespace(flock=self.flock, LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, LOCK_SH=1)})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def run_native(self, root, name, args):
        return self.native(args[2:] if args[:1] == ['--actor'] else args)

    def invoke(self, command, payload, actor='operator'):
        path = self.root / (command + '.json')
        path.write_text(json.dumps(payload), encoding='utf-8')
        argv = ['admin.py', '--root', str(self.root), command, 'trial', '--actor', actor,
                '--file', str(path)]
        with patch.object(sys, 'argv', argv), \
                patch.object(admin, 'root_path', return_value=self.root), \
                patch.object(admin, 'run_bd', side_effect=self.run_native), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            admin.main()
        return json.loads(out.getvalue())

    def draft(self):
        return dict(schema_version=1, operation_id='op-1', operation='draft',
                    kind='requirement', title='R01: Intent', key='R01',
                    description='Statement of intent.', acceptance_state='draft',
                    parent='job-1')

    def backfill(self):
        return dict(schema_version=1, operation_id='bf-1', records=[
            dict(task='req-1', kind='requirement', acceptance_state='draft')])

    def test_apply_refuses_an_unlisted_actor_before_any_write(self):
        with self.assertRaisesRegex(ValueError, 'not a server-side configured operator'):
            self.invoke('requirement-apply', self.draft(), actor='rogue')
        self.assertEqual(self.native.writes(), [])
        self.assertFalse((self.project / '.requirement-requests').exists())

    def test_apply_allows_a_listed_actor(self):
        result = self.invoke('requirement-apply', self.draft(), actor='operator')
        self.assertTrue(result['created'])
        self.assertIn('requirement:draft', self.native.row(result['id'])['labels'])

    def test_admin_fresh_id_cannot_claim_requirement_revision(self):
        task = self.invoke('requirement-apply', self.draft())['id']
        revised = dict(self.draft(), task=task, operation='revise', operation_id='host-revise',
                       revision=2, description='Revised intent.')
        del revised['parent']
        self.assertEqual(2, self.invoke('requirement-apply', revised)['revision'])
        self.assertTrue(self.invoke('requirement-apply', revised)['reconciled'])
        journal = self.project / rr.JOURNAL
        receipts = {p.name: p.read_bytes() for p in journal.glob('*.json')}
        writes = self.native.writes()
        with self.assertRaisesRegex(ValueError, r'Revision 2 .*already.*operator'):
            self.invoke('requirement-apply', dict(revised, operation_id='host-fresh'))
        self.assertEqual(writes, self.native.writes())
        self.assertEqual(receipts, {p.name: p.read_bytes() for p in journal.glob('*.json')})
        self.assertEqual(3, self.invoke('requirement-apply',
                                      dict(revised, operation_id='host-next', revision=3))['revision'])

    def test_backfill_refuses_an_unlisted_actor_before_any_write(self):
        with self.assertRaisesRegex(ValueError, 'not a server-side configured operator'):
            self.invoke('requirement-backfill', self.backfill(), actor='rogue')
        self.assertEqual(self.native.writes(), [])
        self.assertFalse((self.project / '.requirement-backfills').exists())

    def test_backfill_allows_a_listed_actor(self):
        result = self.invoke('requirement-backfill', self.backfill(), actor='operator')
        self.assertTrue(result['changed'])
        self.assertIn('requirement:draft', self.native.row('req-1')['labels'])

    def test_apply_refuses_when_no_allowlist_is_configured(self):
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'password': 'x', 'unit': 'none'}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'No operator allowlist'):
            self.invoke('requirement-apply', self.draft(), actor='operator')
        self.assertEqual(self.native.writes(), [])
        self.assertFalse((self.project / '.requirement-requests').exists())

    def test_apply_refuses_a_shell_allowlist_that_disagrees_with_the_file(self):
        # `ORCHESTRA_OPERATORS` is not an authority source; a value that differs
        # from the deployment configuration is refused before any write, exactly
        # as void-record does with operators(root, strict=True).
        with patch.dict(os.environ, {'ORCHESTRA_OPERATORS': 'rogue'}):
            with self.assertRaisesRegex(ValueError, 'ORCHESTRA_OPERATORS'):
                self.invoke('requirement-apply', self.draft(), actor='operator')
        self.assertEqual(self.native.writes(), [])
        self.assertFalse((self.project / '.requirement-requests').exists())

    def test_library_refuses_an_unlisted_actor_before_any_write(self):
        with self.assertRaisesRegex(ValueError, 'not a server-side configured operator'):
            rr.apply_native(self.draft(), 'rogue', self.native, self.project,
                            operator=True, operators=frozenset({'operator'}))
        with self.assertRaisesRegex(ValueError, 'not a server-side configured operator'):
            rr.backfill(self.backfill(), 'rogue', self.native, self.project,
                        operators=frozenset({'operator'}))
        self.assertEqual(self.native.writes(), [])
        self.assertFalse((self.project / '.requirement-requests').exists())
        self.assertFalse((self.project / '.requirement-backfills').exists())


if __name__ == '__main__':
    unittest.main()
