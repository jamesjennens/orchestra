import copy
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coordination


CHILD = {'operation': 'create-child', 'request_id': 'session/request1',
         'parent': 'sample-job', 'title': 'Bounded contribution',
         'description': 'Keep this exact intent.', 'type': 'task'}
DECISION = {'operation': 'create-child', 'request_id': 'session/decision1',
            'parent': 'sample-job', 'title': 'Bounded decision',
            'description': '## Decision\nUse it.\n## Rationale\nBecause.\n## Alternatives Considered\nNone.',
            'type': 'decision'}
MERGE = {'operation': 'merge-acquire', 'task': 'sample-task', 'target': 'main@commit1'}


class Native:
    """Stateful native seam: distinguish a failed write from a lost response.

    `bd_validate_decisions` models bd 1.2.2's own rule: a decision needs its
    section names present case-insensitively as substrings, so every heading
    spelling bd accepts also passes the preflight.
    """

    def __init__(self):
        self.calls = []
        self.issues = []
        self.details = {}
        self.holder = None
        self.slot_exists = True
        self.check_override = None
        self.create_outcome = 'ok'
        self.acquire_outcome = 'ok'
        self.show_fails = False
        self.refuse_preflight = None
        self.bd_validate_decisions = True
        self.drop_request_label = False
        self.hide_label_reads = 0
        self.creator = 'alice'

    def remember(self, issue, args):
        self.details[issue['id']] = {
            'id': issue['id'], 'title': args[args.index('--title') + 1],
            'created_by': self.creator, 'parent': args[args.index('--parent') + 1]}

    def section_refusal(self, args):
        if not self.bd_validate_decisions or args[args.index('--type') + 1] != 'decision':
            return
        description = args[args.index('--description') + 1].lower()
        missing = [name for name in ('Decision', 'Rationale', 'Alternatives Considered')
                   if name.lower() not in description]
        if missing:
            raise ValueError('missing required sections for decision: ' + ', '.join(missing))

    def __call__(self, args):
        self.calls.append(list(args))
        if args == ['export', '--all']:
            # merge-acquire reads the export for a stored hold (kittrial-5bb.10 review
            # item 4) whatever the review-writes switch says; this stub holds no rows.
            # kittrial-jszp: the exact rows `show` below supplies (no hold), one JSON line each.
            return '{"id": "sample-task"}\n{"id": "sample-other"}\n'
        if args[0] == 'list':
            if self.hide_label_reads > 0:
                self.hide_label_reads -= 1
                return '[]'
            label = args[args.index('--label') + 1]
            return json.dumps([issue for issue in self.issues if label in issue['labels']])
        if args[0] == 'create':
            if '--dry-run' in args:
                if self.refuse_preflight is not None:
                    raise ValueError(self.refuse_preflight)
                self.section_refusal(args)
                return json.dumps({'dry_run': True})
            if self.create_outcome == 'not-written':
                raise RuntimeError('uncertain native failure')
            labels = args[args.index('--labels') + 1].split(',')
            if self.drop_request_label:
                # bd committed the issue, then the request-label write failed and
                # the command exited nonzero without the request label.
                labels = [label for label in labels if not label.startswith('request:')]
            issue = {'id': 'sample-job.%d' % (len(self.issues) + 7), 'labels': labels}
            self.issues.append(issue)
            self.remember(issue, args)
            if self.drop_request_label:
                raise ValueError('adding labels: database is locked')
            if self.create_outcome == 'stale-label-read':
                # The commit exists, but it is not visible to the next label read.
                self.hide_label_reads = 1
                raise ValueError('create reported failure after committing')
            if self.create_outcome == 'lost-response':
                raise RuntimeError('write committed, response lost')
            if self.create_outcome == 'malformed-response':
                return 'not JSON'
            return json.dumps(issue)
        if args[0] == 'show':
            if self.show_fails:
                raise RuntimeError('task missing')
            return json.dumps([self.details.get(args[1], {'id': args[1]})])
        if args[:2] == ['merge-slot', 'create']:
            # bd 1.2.2 create is idempotent: an existing slot returns
            # {"id": ..., "status": "open"} with rc 0, never a refusal.
            self.slot_exists = True
            return json.dumps({'created': True})
        if args[:2] == ['merge-slot', 'check']:
            if self.check_override is not None:
                # A planted check answer, for the shapes bd 1.2.2 does not send today
                # (kittrial-5bb.202 review `damaged-test-looser-than-main`).
                return json.dumps(self.check_override)
            if not self.slot_exists:
                # EXACT real bd 1.2.2 missing-slot JSON: `available` IS present
                # (false) alongside `error`, and the command exits 0.
                return json.dumps({'available': False, 'error': 'not found',
                                   'id': 'pp-merge-slot'})
            # A real state always carries holder and waiters, including a held
            # slot (available false with a holder).
            return json.dumps({'available': self.holder is None,
                               'holder': self.holder, 'waiters': None})
        if args[:2] == ['merge-slot', 'acquire']:
            if self.acquire_outcome == 'not-written':
                raise RuntimeError('acquire response uncertain')
            if self.holder is not None:
                return json.dumps({'acquired': False, 'holder': self.holder})
            self.holder = args[args.index('--holder') + 1]
            if self.acquire_outcome == 'lost-response':
                raise RuntimeError('acquire committed, response lost')
            return json.dumps({'acquired': True, 'holder': self.holder})
        if args[:2] == ['merge-slot', 'release']:
            self.holder = None
            return json.dumps({'released': True})
        raise AssertionError('unexpected native command: ' + repr(args))

    def count(self, *prefix):
        return sum(call[:len(prefix)] == list(prefix) for call in self.calls)

    def count_create(self):
        return sum(1 for call in self.calls if call[0] == 'create' and '--dry-run' not in call)

    def count_dry_run(self):
        return sum(1 for call in self.calls if call[0] == 'create' and '--dry-run' in call)


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.native = Native()

    def apply(self, payload, actor='alice'):
        return coordination.apply_native(copy.deepcopy(payload), actor, self.native, self.project)

    def test_same_bytes_accepts_only_identical_undamaged_text(self):
        target = self.project / 'target.json'
        target.write_text('payload', encoding='utf-8')
        self.assertTrue(coordination._same_bytes(target, 'payload'))
        self.assertFalse(coordination._same_bytes(target, 'different'))
        self.assertFalse(coordination._same_bytes(self.project / 'missing.json', 'payload'))
        target.write_bytes(b'\xff')
        self.assertFalse(coordination._same_bytes(target, 'payload'))
        directory = self.project / 'directory.json'
        directory.mkdir()
        self.assertFalse(coordination._same_bytes(directory, 'payload'))

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'FIFOs are POSIX-only')
    def test_same_bytes_fifo_answers_at_once(self):
        target = self.project / 'target.json'
        os.mkfifo(str(target))
        outcome = []
        worker = threading.Thread(target=lambda: outcome.append(coordination._same_bytes(target, 'payload')),
                                  daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), 'the coordination comparison blocked')
        self.assertEqual(outcome, [False])

    def test_child_repeat_uses_returned_native_id_without_second_create(self):
        self.assertEqual(self.apply(CHILD), {'id': 'sample-job.7', 'reconciled': False})
        self.assertEqual(self.apply(CHILD), {'id': 'sample-job.7', 'reconciled': True})
        self.assertEqual(self.native.count_create(), 1)
        self.assertEqual(self.native.count_dry_run(), 1)
        create = next(c for c in self.native.calls if c[0] == 'create' and '--dry-run' not in c)
        self.assertEqual(create[create.index('--parent') + 1], CHILD['parent'])
        self.assertIn('--no-inherit-labels', create)
        preflight = next(c for c in self.native.calls if c[0] == 'create' and '--dry-run' in c)
        self.assertEqual([a for a in preflight if a != '--dry-run'], create)

    def test_child_without_new_fields_keeps_legacy_digest_arguments_and_result(self):
        legacy_digest = '37e924490c48d5a7e1252eae3120e806ba9501253e147d51028e02fda7521fd5'
        self.assertEqual({'id': 'sample-job.7', 'reconciled': False}, self.apply(CHILD))
        create = next(c for c in self.native.calls if c[0] == 'create' and '--dry-run' not in c)
        self.assertEqual(['create', '--title', CHILD['title'], '--parent', CHILD['parent'],
                          '--description', CHILD['description'], '--type', CHILD['type'],
                          '--no-inherit-labels', '--labels',
                          'request:efac7609acb5950956d6bf6a1ac80ef8a79fc50519b479dfd5b0b5b011d58c99,request-content:' + legacy_digest,
                          '--json'], create)
        receipt = json.loads(next((self.project / '.coordination-requests').iterdir()).read_text())
        self.assertEqual(legacy_digest, receipt['sha256'])
        self.assertEqual({'id': 'sample-job.7', 'reconciled': True}, self.apply(CHILD))

    def test_child_fields_use_the_shared_assignment_callback_for_both_native_calls(self):
        seen = []
        def assignment(args):
            seen.append(list(args))
            resolved = list(args)
            resolved[resolved.index('--assignee') + 1] = 'session-resolved'
            return resolved
        payload = dict(CHILD, assignee='Worker One', priority=1)
        result = coordination.apply_native(payload, 'alice', self.native, self.project,
                                          create_assignment=assignment)
        self.assertEqual({'id': 'sample-job.7', 'reconciled': False}, result)
        self.assertEqual(1, len(seen))
        create = next(c for c in self.native.calls if c[0] == 'create' and '--dry-run' not in c)
        self.assertEqual('session-resolved', create[create.index('--assignee') + 1])
        self.assertEqual('1', create[create.index('--priority') + 1])
        preflight = next(c for c in self.native.calls if c[0] == 'create' and '--dry-run' in c)
        self.assertEqual([a for a in preflight if a != '--dry-run'], create)

    def test_child_assignment_and_priority_refusals_write_no_issue_or_receipt(self):
        def refuse_assignment(args):
            raise ValueError('assignee is unknown')
        with self.assertRaisesRegex(ValueError, 'assignee'):
            coordination.apply_native(dict(CHILD, assignee='nobody'), 'alice', self.native,
                                      self.project, create_assignment=refuse_assignment)
        self.native.refuse_preflight = 'invalid priority "9"'
        with self.assertRaisesRegex(ValueError, 'priority'):
            coordination.apply_native(dict(CHILD, request_id='session/bad-priority', priority=9),
                                      'alice', self.native, self.project)
        self.assertEqual([], self.native.issues)
        self.assertEqual([], list((self.project / '.coordination-requests').iterdir()))

    def test_lost_and_malformed_create_response_reconcile_without_duplicates(self):
        for outcome in ('lost-response', 'malformed-response'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                native = Native()
                native.create_outcome = outcome
                with self.assertRaises((ValueError, RuntimeError)):
                    coordination.apply_native(CHILD, 'alice', native, Path(tmp))
                result = coordination.apply_native(CHILD, 'alice', native, Path(tmp))
                self.assertEqual(result, {'id': 'sample-job.7', 'reconciled': True})
                self.assertEqual(native.count_create(), 1)

    def test_reserved_request_without_native_issue_fails_closed(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(CHILD)
        self.native.create_outcome = 'ok'
        with self.assertRaisesRegex(ValueError, 'Reserved request'):
            self.apply(CHILD)
        self.assertEqual(self.native.count_create(), 1)
        self.assertEqual(self.native.issues, [])

    def test_same_request_cannot_change_actor_or_content(self):
        self.apply(CHILD)
        with self.assertRaisesRegex(ValueError, 'different content or actor'):
            self.apply(CHILD, actor='bob')
        for field, value in (('title', 'different'), ('parent', 'another-job'),
                             ('description', 'new intent'), ('type', 'bug'),
                             ('assignee', 'bob'), ('priority', 1)):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, 'different content or actor'):
                    self.apply(dict(CHILD, **{field: value}))
        self.assertEqual(self.native.count_create(), 1)

    def test_native_content_conflict_detected_even_without_local_receipt(self):
        self.apply(CHILD)
        for receipt in (self.project / '.coordination-requests').iterdir():
            receipt.unlink()
        with self.assertRaisesRegex(ValueError, 'Native request content mismatch'):
            self.apply(dict(CHILD, title='changed'))
        self.assertEqual(self.native.count_create(), 1)

    def test_duplicate_native_matches_require_operator_reconciliation(self):
        self.apply(CHILD)
        self.native.issues.append(dict(self.native.issues[0], id='sample-job.8'))
        with self.assertRaisesRegex(ValueError, 'Duplicate native'):
            self.apply(CHILD)
        self.assertEqual(self.native.count_create(), 1)

    def test_receipt_write_failure_after_create_can_reconcile(self):
        atomic = coordination.atomic

        def fail_completion(path, data):
            if data.get('status') == 'complete':
                raise OSError('disk full after native commit')
            atomic(path, data)

        with patch.object(coordination, 'atomic', side_effect=fail_completion):
            with self.assertRaises(OSError):
                self.apply(CHILD)
        self.assertEqual(self.apply(CHILD)['id'], 'sample-job.7')
        self.assertEqual(self.native.count_create(), 1)

    def test_reservation_write_failure_does_not_create_child(self):
        with patch.object(coordination, 'atomic', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.apply(CHILD)
        self.assertEqual(self.native.count_create(), 0)

    def receipt(self):
        files = list((self.project / '.coordination-requests').iterdir())
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding='utf-8'))

    def test_preflight_refusal_reserves_nothing_and_corrected_retry_succeeds(self):
        broken = dict(DECISION, description='## Decision\nUse it.\n## Rationale\nBecause.')
        with self.assertRaisesRegex(ValueError, '## Alternatives Considered'):
            self.apply(broken)
        # Native validation refused before any reservation or issue existed; the
        # request ID stays free rather than being stranded as a failed receipt.
        self.assertEqual(list((self.project / '.coordination-requests').iterdir()), [])
        self.assertEqual(self.native.count_dry_run(), 1)
        self.assertEqual(self.native.count_create(), 0)
        self.assertEqual(self.native.issues, [])
        # bd's own missing-sections message gains the required-heading hint.
        with self.assertRaisesRegex(ValueError, '## Decision, ## Rationale, ## Alternatives Considered'):
            self.apply(broken)
        self.assertEqual(list((self.project / '.coordination-requests').iterdir()), [])
        # The free request ID accepts corrected content and creates one issue.
        self.assertEqual(self.apply(DECISION), {'id': 'sample-job.7', 'reconciled': False})
        self.assertEqual(self.native.count_create(), 1)
        self.assertEqual(len(self.native.issues), 1)
        self.assertEqual(self.receipt()['status'], 'complete')
        self.assertEqual(self.receipt()['actor'], 'alice')

    def test_unrelated_native_refusal_does_not_get_the_section_hint(self):
        self.native.refuse_preflight = 'parent issue sample-job not found'
        with self.assertRaises(ValueError) as caught:
            self.apply(CHILD)
        self.assertIn('parent issue sample-job not found', str(caught.exception))
        self.assertNotIn('section headers', str(caught.exception))
        self.assertEqual(list((self.project / '.coordination-requests').iterdir()), [])
        self.assertEqual(self.native.count_create(), 0)

    def test_bd_valid_decision_header_variants_are_deferred_to_native(self):
        variants = (
            ('prose Rationale:', '## Decision\nD\nDiscussing Rationale: in prose.\n## Alternatives Considered\nA'),
            ('## Rationale:', '## Decision\nD\n## Rationale:\nR\n## Alternatives Considered\nA'),
            ('## 2. Rationale', '## Decision\nD\n## 2. Rationale\nR\n## Alternatives Considered\nA'),
            ('setext', '## Decision\nD\nRationale\n-------\nR\n## Alternatives Considered\nA'),
            ('bold', '## Decision\nD\n**Rationale**\nR\n## Alternatives Considered\nA'),
            ('suffix', '## Decision\nD\n## Rationale and tradeoffs\nR\n## Alternatives Considered\nA'),
            ('trailing ##', '## Decision\nD\n## Rationale ##\nR\n## Alternatives Considered\nA'),
        )
        for index, (name, description) in enumerate(variants):
            with self.subTest(variant=name):
                payload = dict(DECISION, request_id='session/header-%d' % index, description=description)
                self.assertEqual(self.apply(payload), {'id': 'sample-job.%d' % (index + 7), 'reconciled': False})
        self.assertEqual(self.native.count_create(), len(variants))
        self.assertEqual(self.native.count_dry_run(), len(variants))

    def test_preflight_refusal_leaves_the_id_free_for_another_actor(self):
        broken = dict(DECISION, description='## Decision\nD\n## Rationale\nR')
        with self.assertRaises(ValueError):
            self.apply(broken, actor='alice')
        # Nothing was reserved, so a first create under that ID by another actor
        # is not blocked by a receipt that was never written.
        result = coordination.apply_native(copy.deepcopy(DECISION), 'bob', self.native, self.project)
        self.assertEqual(result, {'id': 'sample-job.7', 'reconciled': False})
        self.assertEqual(self.receipt()['status'], 'complete')
        self.assertEqual(self.receipt()['actor'], 'bob')

    def test_real_create_nonzero_after_preflight_stays_pending_and_cannot_duplicate(self):
        # bd commits the issue, then exits nonzero without writing the request
        # label, so the label read cannot see it (reviewer case P1c).
        self.native.drop_request_label = True
        with self.assertRaisesRegex(ValueError, 'uncertain'):
            self.apply(CHILD)
        self.assertEqual(self.receipt()['status'], 'pending')
        self.assertEqual(self.native.count_dry_run(), 1)
        self.assertEqual(self.native.count_create(), 1)
        self.assertEqual(len(self.native.issues), 1)
        with self.assertRaisesRegex(ValueError, 'Reserved request'):
            self.apply(CHILD)
        self.assertEqual(self.native.count_create(), 1)
        self.assertEqual(len(self.native.issues), 1)

    def test_stale_label_read_after_real_create_stays_pending(self):
        # The commit is visible only after the refused-create label read (P1b);
        # no label read decides the outcome any more, so it stays pending.
        self.native.create_outcome = 'stale-label-read'
        with self.assertRaisesRegex(ValueError, 'uncertain'):
            self.apply(CHILD)
        self.assertEqual(self.receipt()['status'], 'pending')
        with self.assertRaisesRegex(ValueError, 'Reserved request'):
            self.apply(CHILD)
        with self.assertRaisesRegex(ValueError, 'different content or actor'):
            self.apply(dict(CHILD, title='edited'))
        self.assertEqual(self.native.count_create(), 1)
        self.assertEqual(len(self.native.issues), 1)

    def test_failed_receipt_stays_bound_to_the_original_actor(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(CHILD, actor='alice')
        coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                       'confirmed no issue', 'failed', self.native)
        with self.assertRaisesRegex(ValueError, 'different content or actor'):
            self.apply(CHILD, actor='bob')
        self.assertEqual(self.native.count_create(), 1)
        self.native.create_outcome = 'ok'
        self.assertEqual(self.apply(dict(CHILD, title='corrected'), actor='alice')['id'], 'sample-job.7')
        self.assertEqual(self.native.count_create(), 2)

    def test_released_receipt_stays_bound_to_the_original_actor(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(CHILD, actor='alice')
        coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                       'confirmed no issue', 'released', self.native)
        with self.assertRaisesRegex(ValueError, 'different content or actor'):
            self.apply(CHILD, actor='bob')
        self.assertEqual(self.native.count_create(), 1)

    def test_any_actor_release_opens_the_id_to_another_actor(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(CHILD, actor='alice')
        coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                       'handover to bob', 'released', self.native, any_actor=True)
        self.native.create_outcome = 'ok'
        self.assertEqual(self.apply(CHILD, actor='bob')['id'], 'sample-job.7')
        self.assertEqual(self.native.count_create(), 2)
        self.assertTrue(any(entry.get('reconciliation', {}).get('any_actor')
                            for entry in self.receipt()['history']))

    def test_uncertain_create_keeps_pending_reservation(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(CHILD)
        self.assertEqual(self.receipt()['status'], 'pending')
        with self.assertRaisesRegex(ValueError, 'Reserved request'):
            self.apply(CHILD)

    def test_merge_nonholder_cannot_release_or_acquire(self):
        self.apply(MERGE)
        with self.assertRaisesRegex(ValueError, 'Only the current holder'):
            self.apply({'operation': 'merge-release'}, actor='bob')
        self.assertEqual(self.apply(MERGE, actor='bob'), {'acquired': False, 'holder': 'alice'})
        self.assertEqual(self.native.count('merge-slot', 'release'), 0)
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 1)

    def test_same_holder_reacquires_only_exact_context(self):
        self.apply(MERGE)
        self.assertTrue(self.apply(MERGE)['reconciled'])
        for field, value in (('task', 'sample-other'), ('target', 'main@commit2')):
            with self.assertRaisesRegex(ValueError, 'different or missing context'):
                self.apply(dict(MERGE, **{field: value}))
        (self.project / '.merge-context.json').unlink()
        with self.assertRaisesRegex(ValueError, 'different or missing context'):
            self.apply(MERGE)
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 1)

    def test_uncertain_merge_acquire_reconciles_recorded_holder(self):
        self.native.acquire_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            self.apply(MERGE)
        self.assertTrue(self.apply(MERGE)['reconciled'])
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 1)

    def test_unwritten_merge_acquire_can_retry_after_native_check(self):
        self.native.acquire_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            self.apply(MERGE)
        self.native.acquire_outcome = 'ok'
        self.assertTrue(self.apply(MERGE)['acquired'])
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 2)

    def test_missing_task_or_context_write_failure_prevents_native_acquire(self):
        self.native.show_fails = True
        with self.assertRaises(RuntimeError):
            self.apply(MERGE)
        self.native.show_fails = False
        with patch.object(coordination, 'atomic', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.apply(MERGE)
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 0)

    def test_release_keeps_audit_context_but_check_reports_no_current_context(self):
        self.apply(MERGE)
        self.assertTrue(self.apply({'operation': 'merge-release'})['released'])
        self.assertTrue((self.project / '.merge-context.json').exists())
        self.assertIsNone(self.apply({'operation': 'merge-check'})['context'])
        self.assertEqual(self.apply({'operation': 'merge-release'}),
                         {'released': False, 'available': True})
        self.assertEqual(self.native.count('merge-slot', 'release'), 1)

    def test_merge_slot_missing_predicate_matches_real_bd_shapes(self):
        # True for the exact real bd 1.2.2 missing-slot JSON (note `available`
        # is present), for a non-dict, for an error-only or unavailable dict
        # with no holder/waiters, and for an empty/unrecognized check result.
        for state in (None, 'not JSON',
                      {'available': False, 'error': 'not found', 'id': 'pp-merge-slot'},
                      {'error': 'not found'},
                      {'available': False},
                      {},
                      {'unexpected': 'shape'}):
            with self.subTest(state=state):
                self.assertTrue(coordination.merge_slot_missing(state))
        # False for a real state: holder and waiters are always present, even
        # for a held slot (available false WITH a holder).
        for state in ({'available': True, 'holder': None, 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'holder': 'alice', 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'holder': None, 'id': 'pp-merge-slot', 'waiters': ['bob']}):
            with self.subTest(state=state):
                self.assertFalse(coordination.merge_slot_missing(state))

    def test_merge_slot_damaged_predicate_is_the_unavailable_row_without_a_holder(self):
        """kittrial-5bb.202: the damaged shape is available false and no holder.

        Including the failing shape the review pinned (review `damaged-test-looser-than-main`):
        an answer that is unavailable and carries ``waiters`` but NO ``holder`` key at all was
        refused as damaged on main, and the rev-1 tip let it through (``'holder' in state``).
        """
        for state in ({'available': False, 'holder': None, 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'holder': None, 'id': 'pp-merge-slot'},
                      {'available': False, 'holder': None, 'waiters': ['bob']},
                      # The reviewer's f2.py shape: no `holder` key, `waiters` present. Main's answer.
                      {'available': False, 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'id': 'pp-merge-slot', 'waiters': ['bob']}):
            with self.subTest(state=state):
                self.assertTrue(coordination.merge_slot_damaged(state))
        # A free slot, a held slot and every missing shape are not damaged: the two never
        # overlap for a caller that tests missing first.
        for state in ({'available': True, 'holder': None, 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'holder': 'alice', 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'error': 'not found', 'id': 'pp-merge-slot'},
                      {'error': 'not found'}, {'available': False}, {}, None, 'not JSON'):
            with self.subTest(state=state):
                self.assertFalse(coordination.merge_slot_damaged(state))
        # The damaged shapes are not missing either: a caller tests missing first and then damaged.
        for state in ({'available': False, 'holder': None, 'id': 'pp-merge-slot', 'waiters': None},
                      {'available': False, 'holder': None, 'waiters': ['bob']},
                      {'available': False, 'id': 'pp-merge-slot', 'waiters': None}):
            with self.subTest(state=state):
                self.assertFalse(coordination.merge_slot_missing(state))

    def test_an_unavailable_check_without_a_holder_key_is_refused_as_damaged(self):
        """The reviewer's f2.py run on the rev-1 tip (kittrial-5bb.202 review item 2).

        ``python3 f2.py main`` refused merge-check and merge-release for
        ``{"available": false, "id": "pp-merge-slot", "waiters": null}``; the rev-1 tip
        accepted the check and refused the release only for the holder rule. Main's answer
        is kept: the shape is damaged, nothing is acquired or released and no context is kept.
        """
        self.native.check_override = {'available': False, 'id': 'pp-merge-slot', 'waiters': None}
        for payload in ({'operation': 'merge-check'}, MERGE, {'operation': 'merge-release'}):
            with self.subTest(operation=payload['operation']):
                with self.assertRaisesRegex(ValueError, 'damaged'):
                    self.apply(payload)
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 0)
        self.assertEqual(self.native.count('merge-slot', 'release'), 0)
        self.assertEqual(self.native.count('merge-slot', 'create'), 0)
        self.assertFalse((self.project / '.merge-context.json').exists())

    def test_missing_slot_refuses_check_acquire_and_release_naming_create(self):
        self.native.slot_exists = False
        for payload in ({'operation': 'merge-check'}, MERGE, {'operation': 'merge-release'}):
            with self.subTest(operation=payload['operation']):
                with self.assertRaisesRegex(ValueError, 'merge-create') as caught:
                    self.apply(payload)
                # The native detail is preserved in the refusal.
                self.assertIn('not found', str(caught.exception))
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 0)
        self.assertEqual(self.native.count('merge-slot', 'release'), 0)
        self.assertFalse((self.project / '.merge-context.json').exists())

    def test_held_slot_is_not_missing_and_its_holder_releases(self):
        # available false WITH a holder is a valid held slot, not a missing one.
        self.assertTrue(self.apply(MERGE)['acquired'])
        self.assertEqual(self.native.holder, 'alice')
        self.assertEqual(self.apply({'operation': 'merge-check'})['holder'], 'alice')
        self.assertTrue(self.apply({'operation': 'merge-release'})['released'])
        self.assertIsNone(self.native.holder)

    def test_fresh_project_create_then_acquire_and_release(self):
        self.native.slot_exists = False
        # The real missing shape is refused before the slot exists...
        with self.assertRaisesRegex(ValueError, 'merge-create'):
            self.apply(MERGE)
        self.assertFalse((self.project / '.merge-context.json').exists())
        # ...creating it (what add-project's provision does) makes it usable.
        self.assertTrue(self.apply({'operation': 'merge-create'})['created'])
        self.assertTrue(self.apply({'operation': 'merge-check'})['available'])
        self.assertTrue(self.apply(MERGE)['acquired'])
        self.assertEqual(self.native.holder, 'alice')
        self.assertTrue(self.apply({'operation': 'merge-release'})['released'])
        self.assertIsNone(self.native.holder)
        self.assertEqual(self.native.count('merge-slot', 'create'), 1)
        self.assertEqual(self.native.count('merge-slot', 'acquire'), 1)
        self.assertEqual(self.native.count('merge-slot', 'release'), 1)


class ReconcileTests(unittest.TestCase):
    """Operator release of a reservation with no native issue, audited and idempotent."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.native = Native()

    def pending(self):
        self.native.create_outcome = 'not-written'
        with self.assertRaises(RuntimeError):
            coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)

    def receipt(self):
        return json.loads(next((self.project / '.coordination-requests').iterdir()).read_text(encoding='utf-8'))

    def stuck(self, actor=None):
        """Write the real deployed receipt shape ({sha256,status:pending}, no actor)."""
        identity = coordination.content_hash({'request_id': CHILD['request_id']})
        digest = coordination.content_hash({'actor': 'legacy-original', 'payload': CHILD})
        journal = self.project / '.coordination-requests'
        journal.mkdir(exist_ok=True)
        record = {'sha256': digest, 'status': 'pending'}
        if actor is not None:
            record['actor'] = actor
        (journal / (identity + '.json')).write_text(json.dumps(record), encoding='utf-8')
        return digest

    def test_operator_reconcile_is_audited_and_idempotent(self):
        self.pending()
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'native validation refused before the fix', 'released',
                                                self.native, at='2026-09-25T00:00:00Z')
        self.assertEqual(result, {'request_id': CHILD['request_id'], 'status': 'released', 'reconciled': True,
                                  'reconciliation': {'actor': 'operator-1',
                                                     'reason': 'native validation refused before the fix',
                                                     'disposition': 'released', 'at': '2026-09-25T00:00:00Z'}})
        stored = self.receipt()
        self.assertEqual(stored['status'], 'released')
        self.assertEqual(stored['reconciliation'], result['reconciliation'])
        again = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                               'native validation refused before the fix', 'released',
                                               self.native, at='2026-09-26T00:00:00Z')
        self.assertTrue(again['already'])
        self.assertFalse(again['reconciled'])
        self.assertEqual(self.receipt(), stored)
        # A released request ID accepts the same content on a corrected retry.
        self.native.create_outcome = 'ok'
        self.assertEqual(coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)['id'],
                         'sample-job.7')

    def test_reconcile_refuses_when_native_issue_exists(self):
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)
        with self.assertRaisesRegex(ValueError, 'already exists'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'checked',
                                           'released', self.native)

    def test_differing_reconcile_retry_reports_the_conflict(self):
        self.pending()
        first = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                               'confirmed no issue', 'released', self.native,
                                               at='2026-09-25T00:00:00Z')
        self.assertTrue(first['reconciled'])
        stored = self.receipt()
        for actor, reason, disposition, any_actor in (
                ('operator-2', 'confirmed no issue', 'released', False),
                ('operator-1', 'a different reason', 'released', False),
                ('operator-1', 'confirmed no issue', 'failed', False),
                ('operator-1', 'confirmed no issue', 'released', True)):
            with self.subTest(actor=actor, reason=reason, disposition=disposition, any_actor=any_actor):
                with self.assertRaisesRegex(ValueError, 'Reconciliation conflict'):
                    coordination.reconcile_request(self.project, CHILD['request_id'], actor, reason,
                                                   disposition, self.native, any_actor=any_actor)
                self.assertEqual(self.receipt(), stored)

    def test_reconcile_any_actor_only_with_a_release(self):
        self.pending()
        with self.assertRaisesRegex(ValueError, 'released disposition'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'checked',
                                           'failed', self.native, any_actor=True)

    def test_reconcile_completes_the_receipt_from_a_labelled_native_issue(self):
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)
        issue = {'id': 'sample-job.7', 'title': CHILD['title'], 'creator': 'alice',
                 'parent': CHILD['parent']}
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'issue exists without a completed receipt',
                                                'complete', self.native, issue_id='sample-job.7',
                                                at='2026-09-25T00:00:00Z')
        self.assertEqual(result, {'request_id': CHILD['request_id'], 'status': 'complete', 'reconciled': True,
                                  'id': 'sample-job.7', 'issue': issue,
                                  'reconciliation': {'actor': 'operator-1',
                                                     'reason': 'issue exists without a completed receipt',
                                                     'disposition': 'complete', 'at': '2026-09-25T00:00:00Z',
                                                     'completed_from': 'native', 'issue': issue}})
        stored = self.receipt()
        self.assertEqual(stored['status'], 'complete')
        self.assertEqual(stored['id'], 'sample-job.7')
        self.assertEqual(stored['actor'], 'alice')
        self.assertEqual(stored['reconciliation']['issue'], issue)
        # The original actor's identical create reconciles to the completed issue.
        self.assertEqual(coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project),
                         {'id': 'sample-job.7', 'reconciled': True})
        self.assertEqual(self.native.count_create(), 1)

    def test_reconcile_complete_requires_an_explicit_issue_id(self):
        self.pending()
        with self.assertRaisesRegex(ValueError, 'issue-id'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'checked',
                                           'complete', self.native)
        self.assertEqual(self.receipt()['status'], 'pending')

    def test_reconcile_complete_refuses_a_planted_same_label_issue(self):
        # A raw contributor can compute request:<sha(request_id)> and create an
        # issue carrying that label; it must not be accepted as the reservation.
        self.pending()
        identity = coordination.content_hash({'request_id': CHILD['request_id']})
        self.native.issues.append({'id': 'pp-k3n', 'labels': ['request:' + identity]})
        self.native.details['pp-k3n'] = {'id': 'pp-k3n', 'title': 'Planted by contributor',
                                         'created_by': 'mallory', 'parent': 'attacker-job'}
        with self.assertRaisesRegex(ValueError, 'request-content'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'attached',
                                           'complete', self.native, issue_id='pp-k3n')
        self.assertNotIn('id', self.receipt())

    def test_released_receipt_ignores_a_planted_same_label_issue(self):
        # A planted issue carrying only the guessable request: label must not
        # block an operator from releasing the stuck reservation either.
        self.pending()
        identity = coordination.content_hash({'request_id': CHILD['request_id']})
        self.native.issues.append({'id': 'pp-k3n', 'labels': ['request:' + identity]})
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'planted issue is not ours', 'released', self.native)
        self.assertEqual(result['status'], 'released')
        self.assertEqual(self.receipt()['status'], 'released')

    def test_reconcile_complete_reads_back_parent_creator_and_title(self):
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'lost response', 'complete', self.native,
                                                issue_id='sample-job.7')
        self.assertEqual(result['issue'], {'id': 'sample-job.7', 'title': CHILD['title'],
                                           'creator': 'alice', 'parent': CHILD['parent']})
        self.assertEqual(self.receipt()['reconciliation']['issue'], result['issue'])

    def test_reconcile_complete_refuses_a_different_explicit_issue(self):
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)
        with self.assertRaisesRegex(ValueError, 'does not match'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'lost',
                                           'complete', self.native, issue_id='sample-job.99')

    def test_identical_complete_retry_is_idempotent(self):
        self.native.create_outcome = 'lost-response'
        with self.assertRaises(RuntimeError):
            coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)
        coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                       'lost response', 'complete', self.native,
                                       issue_id='sample-job.7', at='2026-09-25T00:00:00Z')
        stored = self.receipt()
        again = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                               'lost response', 'complete', self.native,
                                               issue_id='sample-job.7', at='2026-09-26T00:00:00Z')
        self.assertTrue(again['already'])
        self.assertFalse(again['reconciled'])
        self.assertEqual(again['status'], 'complete')
        self.assertEqual(again['id'], 'sample-job.7')
        self.assertEqual(self.receipt(), stored)
        for actor, issue_id in (('operator-2', 'sample-job.7'), ('operator-1', 'sample-job.99')):
            with self.subTest(actor=actor, issue_id=issue_id):
                with self.assertRaisesRegex(ValueError, 'already complete'):
                    coordination.reconcile_request(self.project, CHILD['request_id'], actor,
                                                   'lost response', 'complete', self.native,
                                                   issue_id=issue_id)

    def test_reconcile_complete_requires_a_labelled_native_issue(self):
        self.pending()
        with self.assertRaisesRegex(ValueError, 'No labelled native issue'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'checked',
                                           'complete', self.native, issue_id='sample-job.7')

    def test_actorless_receipt_refuses_a_plain_release_or_failure(self):
        # The real deployed receipts are {sha256,status:pending} with no actor. A
        # plain released/failed would store actor None and lock the ID forever.
        self.stuck()
        for disposition in ('released', 'failed'):
            with self.subTest(disposition=disposition):
                with self.assertRaisesRegex(ValueError, 'no actor'):
                    coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                   'plain', disposition, self.native)
        self.assertEqual(self.receipt()['status'], 'pending')

    def test_actorless_receipt_released_with_any_actor_frees_the_id(self):
        self.stuck()
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'open the actorless ID', 'released', self.native,
                                                any_actor=True, at='2026-09-25T00:00:00Z')
        self.assertTrue(result['reconciled'])
        self.assertTrue(result['reconciliation']['any_actor'])
        self.assertIsNone(self.receipt()['actor'])
        self.assertEqual(coordination.apply_native(copy.deepcopy(CHILD), 'bob', self.native, self.project)['id'],
                         'sample-job.7')

    def test_actorless_receipt_failed_with_any_actor_frees_the_id(self):
        self.stuck()
        with self.assertRaisesRegex(ValueError, 'no actor'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                           'mark failed', 'failed', self.native)
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'mark failed open', 'failed', self.native, any_actor=True)
        self.assertTrue(result['reconciliation']['any_actor'])
        self.assertEqual(coordination.apply_native(copy.deepcopy(CHILD), 'bob', self.native, self.project)['id'],
                         'sample-job.7')

    def test_recorded_actorless_release_can_be_upgraded_to_any_actor(self):
        digest = self.stuck()
        identity = coordination.content_hash({'request_id': CHILD['request_id']})
        (self.project / '.coordination-requests' / (identity + '.json')).write_text(json.dumps(
            {'sha256': digest, 'status': 'released', 'error': 'legacy release',
             'reconciliation': {'actor': 'operator-0', 'reason': 'legacy', 'disposition': 'released',
                                'at': '2026-01-01T00:00:00Z'}}), encoding='utf-8')
        result = coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1',
                                                'upgrade legacy release', 'released', self.native,
                                                any_actor=True, at='2026-09-25T00:00:00Z')
        self.assertTrue(result['upgraded'])
        self.assertTrue(result['reconciliation']['any_actor'])
        self.assertEqual(result['reconciliation']['upgraded_by'], 'operator-1')
        self.assertEqual(coordination.apply_native(copy.deepcopy(CHILD), 'bob', self.native, self.project)['id'],
                         'sample-job.7')

    def test_reconcile_requires_a_reservation(self):
        with self.assertRaisesRegex(ValueError, 'No coordination request reservation'):
            coordination.reconcile_request(self.project, 'missing/request', 'operator-1', 'checked',
                                           'released', self.native)

    def test_reconcile_refuses_a_completed_request(self):
        coordination.apply_native(copy.deepcopy(CHILD), 'alice', self.native, self.project)
        with self.assertRaisesRegex(ValueError, 'already complete'):
            coordination.reconcile_request(self.project, CHILD['request_id'], 'operator-1', 'checked',
                                           'released', self.native)


if __name__ == '__main__':
    unittest.main()
