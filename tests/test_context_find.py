"""Permission-first lexical recovery, independently asserted at the public result boundary."""
import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import context_find as find
import briefing

PROJECT = 'sample'
ACTOR = 'alice/session1'


def row(task='sample-1', text='orthogonal project selection', status='open', comments=None, **fields):
    return dict({'id': task, 'title': 'Project selection', 'description': text,
                 'acceptance_criteria': '', 'status': status, 'issue_type': 'task', 'labels': [],
                 'comments': list(comments or []), 'created_by': ACTOR,
                 'created_at': '2026-01-02T03:04:05Z', 'updated_at': '2026-02-02T03:04:05Z'}, **fields)


def comment(text, cid='comment-1', author=ACTOR, **fields):
    return dict({'id': cid, 'text': text, 'author': author, 'created_at': '2026-01-02T03:04:05Z'}, **fields)


def search(rows, phrase='orthogonal', args=(), actor=ACTOR, kinds=find.KINDS, **kwargs):
    scope = {'project': PROJECT, 'projects': [PROJECT], 'actor': actor,
             'route': 'confined', 'principal': 'person:alice', 'kinds': list(kinds)}
    return find.search(rows, PROJECT, actor, find.parse_args([phrase, *args], actor), scope, **kwargs)


class SearchTests(unittest.TestCase):
    def assert_same_projection(self, before, after):
        for field in before.keys() - {'watermark'}:
            self.assertEqual(before[field], after[field], field)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_task_description_is_recovered_on_closed_task_by_default(self):
        data = [row(status='closed')]
        result = search(data)
        self.assertEqual(1, result['total'])
        self.assertTrue(result['items'][0]['closed'])
        self.assertEqual(0, search(data, args=['--state', 'open'])['total'])
        self.assertEqual('data', result['items'][0]['trust'])
        self.assertEqual('task:sample-1', result['items'][0]['pointer'])

    def test_parent_title_is_not_a_false_comment_or_review_match(self):
        data = [row(text='', comments=[comment('An ACK without the keyword')], title='Orthogonal')]
        result = search(data, args=['--kind', 'comment'])
        self.assertEqual(0, result['total'])

    def test_reserved_record_comments_do_not_become_prose_on_either_reader_shape(self):
        for body in ('Kind: capability-entry-v99\northogonal', '\ufeffKind: owner-answer-v1\r\northogonal',
                     'Kind: lane-state-v1\northogonal', 'Kind: contribution-review-v1\northogonal'):
            with self.subTest(body=body):
                result = search([row(text='', comments=[comment(body)])], args=['--kind', 'comment'])
                self.assertEqual(0, result['total'])

    def test_hidden_matching_documents_cannot_change_visible_statistics(self):
        visible = row(comments=[comment('ordinary orthogonal')])
        before = search([visible], kinds=['task'])
        after = search([dict(visible, comments=visible['comments'] + [comment('hidden orthogonal', 'c-2')])], kinds=['task'])
        for key in ('total', 'coverage', 'items', 'cursor'):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_hidden_reference_rows_do_not_consume_visible_computation_budget(self):
        def virtual_clock():
            ticks = iter(n / 100 for n in range(10000))
            return lambda: next(ticks)
        visible = row()
        hidden = [row('sample-hidden-%d' % n, labels=['reference', 'reference-key:hidden.%d' % n])
                  for n in range(300)]
        before = search([visible], kinds=['task'], clock=virtual_clock())
        after = search(hidden + [visible], kinds=['task'], clock=virtual_clock())
        for key in ('total', 'coverage', 'items', 'cursor', 'stale'):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_unselected_tasks_do_not_exhaust_decision_only_rows(self):
        ordinary = [row('sample-%d' % n) for n in range(8)]
        decision = row('sample-9', issue_type='decision')
        options = dict(args=['--kind', 'decision'], clock=lambda: 0,
                       decision_reader=lambda source: dict(source, attestation='not-attested'))
        with mock.patch.object(find, 'MAX_ROWS', 1):
            expected = search([decision], **options)
            observed = search(ordinary + [decision], **options)
        self.assertEqual(1, expected['total'])
        for field in ('items', 'total', 'coverage', 'cursor', 'stale'):
            self.assertEqual(expected[field], observed[field], field)

    def test_malformed_unselected_decisions_do_not_change_task_coverage(self):
        visible = row()
        identifiable = [row('sample-bad', issue_type='decision', labels=[123]),
                        row('sample-labelled', labels=['decision', 123])]
        for kinds in (['task'], find.KINDS):
            for hidden in identifiable:
                with self.subTest(kinds=kinds, hidden=hidden['id']):
                    options = dict(args=['--kind', 'task'], kinds=kinds)
                    self.assert_same_projection(search([visible], **options), search([visible, hidden], **options))
        # No independent type evidence attributes this damage to decisions.
        damaged = search([visible, row('sample-untyped', labels=[123])], args=['--kind', 'task'])
        self.assertEqual(1, damaged['total'])
        self.assertEqual('partial', damaged['stale'])
        self.assertEqual(1, damaged['coverage']['skipped_malformed'])

    def test_unselected_decisions_do_not_exhaust_task_rows(self):
        visible = row()
        decisions = [row('sample-decision-%d' % n, issue_type='decision') for n in range(8)]
        # The default selection can include independently visible comments on
        # decisions even when the caller cannot read the decision kind.
        decisions[0]['comments'] = [comment('Kind: decision-attest-v1\n{}')]
        with mock.patch.object(find, 'MAX_ROWS', 1):
            for options in (dict(args=['--kind', 'task']),
                            dict(kinds=[kind for kind in find.KINDS if kind != 'decision'])):
                with self.subTest(options=options):
                    before = search([visible], **options)
                    self.assertEqual(1, before['total'])
                    self.assert_same_projection(before, search(decisions + [visible], **options))

    def test_comments_on_unselected_decisions_remain_independently_searchable(self):
        decision = row(issue_type='decision', comments=[comment('orthogonal discussion')])
        answer = search([decision], args=['--kind', 'comment'])
        self.assertEqual(['comment:comment-1'], [item['pointer'] for item in answer['items']])

    def test_merge_slot_reference_capability_and_requirement_rows_are_withheld(self):
        import requirement_http
        import test_capability_records as caps
        import test_reference_records as refs
        import test_requirement_records as requirements
        from coordination import MERGE_SLOT_SUFFIX

        def own(case):
            self.addCleanup(case.doCleanups)
            case.setUp()
            return case

        ref = own(refs.ReferenceCase('runTest'))
        ref.propose(statement='orthogonal primary evidence')
        cap = own(caps.CapabilityCase('runTest'))
        cap.propose(summary='orthogonal primary evidence')
        req = own(requirements.RequirementRecordTests('runTest'))
        req.apply(req.draft(description='orthogonal primary evidence'))

        def served_requirements(rows, check):
            return requirement_http.read_snapshot(req.project, PROJECT, ['list'], rows,
                                                  req.native, [refs.OPERATOR], check_budget=check)

        sources = {
            'ref': (ref.native.rows[0], ref.project, {}),
            'cap': (cap.native.rows[0], cap.project, {}),
            'requirement': (req.native.row('req-1'), req.project,
                            {'requirement_reader': served_requirements}),
        }
        for kind, (anchor, project_path, extra) in sources.items():
            with self.subTest(kind=kind):
                excluded = dict(copy.deepcopy(anchor), id=PROJECT + MERGE_SLOT_SUFFIX)
                options = dict(args=['--kind', kind], operators=[refs.OPERATOR],
                               project_path=project_path, **extra)
                self.assertEqual(1, search([anchor], **options)['total'])
                answer = search([excluded, anchor], **options)
                self.assertEqual([], answer['items'])
                self.assertEqual('partial', answer['stale'])
                self.assertIsNone(answer['cursor'])

    def test_excluded_rows_without_comments_preserve_readable_protected_records(self):
        import requirement_http
        import test_capability_records as caps
        import test_reference_records as refs
        import test_requirement_records as requirements
        from coordination import MERGE_SLOT_SUFFIX

        def own(case):
            self.addCleanup(case.doCleanups)
            case.setUp()
            return case

        ref = own(refs.ReferenceCase('runTest'))
        ref.propose(statement='commentless slot orthogonal evidence')
        cap = own(caps.CapabilityCase('runTest'))
        cap.propose(summary='commentless slot orthogonal evidence')
        req = own(requirements.RequirementRecordTests('runTest'))
        req.apply(req.draft(description='commentless slot orthogonal evidence'))

        def served_requirements(rows, check):
            return requirement_http.read_snapshot(req.project, PROJECT, ['list'], rows,
                                                  req.native, [refs.OPERATOR], check_budget=check)

        sources = {
            'ref': (ref.native.rows[0], ref.project, {}),
            'cap': (cap.native.rows[0], cap.project, {}),
            'requirement': (req.native.row('req-1'), req.project,
                            {'requirement_reader': served_requirements}),
            'decision': (row('sample-decision', issue_type='decision',
                             text='commentless slot orthogonal evidence'), None,
                         {'decision_reader': lambda source: dict(source, attestation='not-attested'),
                          'clock': lambda: 0}),
        }
        shapes = (('slot', PROJECT + MERGE_SLOT_SUFFIX, 'task'),
                  ('event', 'sample-event', 'event'), ('gate', 'sample-gate', 'gate'))
        for kind, (anchor, project_path, extra) in sources.items():
            options = dict(args=['--kind', kind], operators=[refs.OPERATOR],
                           project_path=project_path, **extra)
            for shape, task, issue_type in shapes:
                with self.subTest(kind=kind, shape=shape):
                    excluded = row(task, issue_type=issue_type)
                    del excluded['comments']
                    answer = search([excluded, anchor], **options)
                    self.assertEqual(1, answer['total'], answer)
                    self.assertEqual('current', answer['stale'], answer)

    def test_merge_slot_and_event_malformed_comments_mark_coverage_partial(self):
        from coordination import MERGE_SLOT_SUFFIX
        selected = ['--kind', 'ref', '--kind', 'cap', '--kind', 'requirement']
        for task, issue_type in ((PROJECT + MERGE_SLOT_SUFFIX, 'task'), ('sample-event', 'event')):
            for damaged_comments in ('not-a-list', [None]):
                with self.subTest(task=task, damaged=damaged_comments):
                    damaged = row(task, issue_type=issue_type)
                    damaged['comments'] = damaged_comments
                    answer = search([damaged], args=selected)
                    self.assertEqual([], answer['items'])
                    self.assertEqual('partial', answer['stale'])
                    self.assertGreater(answer['coverage']['skipped_malformed'], 0)
                    self.assertIsNone(answer['cursor'])

    def test_unselected_decision_duplicate_native_id_marks_visible_task_ambiguous(self):
        visible = row()
        decision = row(issue_type='decision', text='A different decision body')
        answer = search([visible, decision], args=['--kind', 'task'])
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_hidden_kind_duplicate_native_id_leaves_visible_answer_unchanged(self):
        visible = row()
        hidden = row(labels=['reference', 'reference-key:hidden'])
        options = dict(args=['--kind', 'task'], kinds=['task'])
        self.assert_same_projection(search([visible], **options), search([visible, hidden], **options))

    def test_fragment_comments_on_unselected_decisions_are_partial(self):
        fragment = comment('Kind: contribution-review-v1\nprotected fragment',
                           body_offset=20, body_total_chars=100)
        decision = row(issue_type='decision', comments=[fragment])
        answer = search([decision], args=['--kind', 'comment'])
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertGreater(answer['coverage']['skipped_malformed'], 0)
        self.assertIsNone(answer['cursor'])

    def test_non_list_comments_on_unselected_decisions_are_partial(self):
        decision = row(issue_type='decision')
        decision['comments'] = {'not': 'a list'}
        answer = search([decision], args=['--kind', 'comment'])
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertGreater(answer['coverage']['skipped_malformed'], 0)
        self.assertIsNone(answer['cursor'])

    def test_unselected_anchors_do_not_exhaust_task_rows(self):
        visible = row()
        sources = [row('sample-ref', labels=['reference', 'reference-key:hidden']),
                   row('sample-cap', labels=['capability', 'capability-key:hidden']),
                   row('sample-req', labels=['requirement'])]
        options = dict(args=['--kind', 'task'])
        with mock.patch.object(find, 'MAX_ROWS', 1):
            before = search([visible], **options)
            self.assertEqual(1, before['total'])
            for anchor in sources:
                with self.subTest(anchor=anchor['id']):
                    self.assert_same_projection(before, search([anchor, visible], **options))

    def test_unselected_prose_does_not_exhaust_task_only_comments(self):
        task = row()
        ordinary = [comment('background', 'c%d' % n) for n in range(8)]
        with mock.patch.object(find, 'MAX_COMMENTS', 1):
            expected = search([task], args=['--kind', 'task'])
            observed = search([dict(task, comments=ordinary)], args=['--kind', 'task'])
        for field in ('items', 'total', 'coverage', 'cursor', 'stale'):
            self.assertEqual(expected[field], observed[field], field)

    def test_malformed_labels_are_unknown_without_losing_visible_matches(self):
        result = search([row(), row('sample-bad', labels=[{}], malformed=True)])
        self.assertEqual(1, result['total'])
        self.assertEqual('partial', result['stale'])
        self.assertEqual(1, result['coverage']['skipped_malformed'])

    def test_malformed_comment_containers_and_members_are_partial(self):
        for bad in ('orthogonal', {}, True, [None], [7], ['orthogonal']):
            with self.subTest(bad=bad):
                data = row()
                data['comments'] = bad
                result = search([data])
                self.assertEqual('partial', result['stale'])
                self.assertTrue(result['total_is_lower_bound'])
                self.assertGreater(result['coverage']['skipped_malformed'], 0)
                self.assertIsNone(result['cursor'])
                self.assertEqual(0, search([data], args=['--kind', 'comment'])['total'])

    def test_unreadable_comments_cannot_change_task_only_scope_statistics(self):
        before = search([row()], kinds=['task'])
        for bad in ('orthogonal', {}, True, [None], [7]):
            with self.subTest(bad=bad):
                data = row()
                data['comments'] = bad
                after = search([data], kinds=['task'])
                for field in ('total', 'coverage', 'items', 'cursor', 'stale'):
                    self.assertEqual(before[field], after[field], field)
                self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_unknown_record_comment_container_does_not_become_task_prose(self):
        data = row(labels=['reference'])
        data['comments'] = True
        result = search([data], args=['--kind', 'task'])
        self.assertEqual(0, result['total'])
        self.assertEqual('partial', result['stale'])

    def test_duplicate_native_ids_do_not_choose_the_first_task_body(self):
        result = search([row(), row(text='A different source body')], args=['--kind', 'task'])
        self.assertEqual(0, result['total'])
        self.assertEqual('partial', result['stale'])
        self.assertIsNone(result['cursor'])
    def test_long_comment_chunks_are_one_hit_and_hash_full_body(self):
        body = 'Prefix\n' + 'long data ' * 1100 + ' orthogonal report tail'
        chunks = [comment(body[:5000], body_offset=0, body_total_chars=len(body)),
                  comment(body[5000:], body_offset=5000, body_total_chars=len(body))]
        result = search([row(text='', comments=chunks)], args=['--kind', 'comment'])
        self.assertEqual(1, result['total'])
        item = result['items'][0]
        self.assertEqual(hashlib.sha256(body.encode()).hexdigest(), item['sha256'])
        self.assertIn('orthogonal', item['excerpt']['text'])
        self.assertLessEqual(len(item['excerpt']['text']), 200)

    def test_hidden_review_chunks_do_not_change_visible_comment_statistics(self):
        body = 'Kind: contribution-review-v1\n' + 'orthogonal protected content ' * 30
        chunks = [comment(body[:90], 'hidden-review', body_offset=0, body_total_chars=len(body)),
                  comment(body[90:], 'hidden-review', body_offset=90, body_total_chars=len(body))]
        visible = comment('orthogonal ordinary evidence')
        before = search([row(text='', comments=[visible])], kinds=['comment'])
        after = search([row(text='', comments=[visible, *chunks])], kinds=['comment'])
        for key in ('total', 'coverage', 'items', 'cursor', 'stale'):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_duplicate_complete_comments_are_one_hit(self):
        c = comment('orthogonal')
        result = search([row(text='', comments=[c, copy.deepcopy(c)])], args=['--kind', 'comment'])
        self.assertEqual(1, result['total'])

    def test_me_means_exact_actor_across_all_readable_tasks(self):
        data = [row('sample-1', text='', status='closed', comments=[comment('orthogonal', author=ACTOR)]),
                row('sample-2', text='', comments=[comment('orthogonal', author='alice/session2')])]
        result = search(data, args=['--kind', 'comment', '--author', 'me'])
        self.assertEqual(['sample-1'], [item['task'] for item in result['items']])

    def test_dates_and_short_task_ids_are_scoped_and_cursor_bound(self):
        data = [row('sample-5bb.12'), row('sample-5bb.13')]
        self.assertEqual(1, search(data, args=['--task', '.12'])['total'])
        self.assertEqual(0, search(data, args=['--since', '2026-01-03'])['total'])
        page = search(data, args=['--limit', '1'])
        self.assertIsNotNone(page['cursor'])
        with self.assertRaisesRegex(ValueError, 'start the search again'):
            search(data, args=['--limit', '1', '--author', ACTOR, '--cursor', page['cursor']])
        with self.assertRaisesRegex(ValueError, 'start the search again'):
            search(data, args=['--limit', '1', '--cursor', page['cursor']], actor='alice/session2')

    def test_short_id_resolves_only_over_searchable_rows(self):
        data = [row('sample-5bb.12'), row('sample-event.12', issue_type='event'),
                row('sample-gate.12', issue_type='gate')]
        answer = search(data, args=['--task', '.12'])
        self.assertEqual(['sample-5bb.12'], [item['task'] for item in answer['items']])

    def test_disallowed_decision_rows_do_not_change_task_projection(self):
        cases = (
            ('duplicate', row(), row(issue_type='decision'), []),
            ('ambiguous-short-id', row('sample-5bb.7'),
             row('pp-secret.7', issue_type='decision'), ['--task', '.7']),
            ('malformed-id', row(), row('bad id!', issue_type='decision'), []),
        )
        for name, visible, hidden, narrowing in cases:
            with self.subTest(name=name):
                options = dict(args=['--kind', 'task', *narrowing], kinds=['task'])
                before = search([visible], **options)
                self.assertEqual(1, before['total'], before)
                self.assert_same_projection(before, search([visible, hidden], **options))

    def test_lone_surrogate_task_source_is_skipped_as_malformed(self):
        damaged = row('sample-surrogate', text='orthogonal \ud800')
        answer = search([damaged], args=['--kind', 'task'])
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertEqual(1, answer['coverage']['skipped_malformed'])
        self.assertIsNone(answer['cursor'])

    def test_lone_surrogate_requirement_fallback_is_skipped_as_malformed(self):
        source = row('req-1', labels=['requirement'])
        record = {'revision': 1, 'sha256': '0' * 64, 'key': 'R01',
                  'title': 'Orthogonal requirement', 'description': 'Damaged \ud800',
                  'acceptance_state': 'draft'}

        def requirement_reader(rows, check):
            return {'items': [{'id': 'req-1', 'current': record, 'accepted': None}]}

        answer = search([source], args=['--kind', 'requirement'],
                        requirement_reader=requirement_reader)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertEqual(1, answer['coverage']['skipped_malformed'])
        self.assertIsNone(answer['cursor'])

    def test_damaged_excluded_rows_do_not_change_task_only_projection(self):
        from coordination import MERGE_SLOT_SUFFIX
        visible = row()
        shapes = ((PROJECT + MERGE_SLOT_SUFFIX, 'task'),
                  ('sample-event', 'event'), ('sample-gate', 'gate'))
        options = dict(args=['--kind', 'task'], kinds=['task'])
        before = search([visible], **options)
        for task, issue_type in shapes:
            for damaged_comments in ('not-a-list', [None]):
                with self.subTest(task=task, damaged_comments=damaged_comments):
                    damaged = row(task, issue_type=issue_type)
                    damaged['comments'] = damaged_comments
                    self.assert_same_projection(before, search([visible, damaged], **options))

    def test_phrase_limit_is_200_characters(self):
        find.parse_args(['a' * 200], ACTOR)
        with self.assertRaisesRegex(ValueError, 'at most 200'):
            find.parse_args(['a' * 201], ACTOR)

    def test_cursor_refuses_extra_fields_and_positions_beyond_the_page(self):
        data = [row('sample-1'), row('sample-2')]
        args = ['--limit', '1']
        page = search(data, args=args)
        token = find._untoken(page['cursor'])
        for change in ({'position': 3}, {'extra': 'field'}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'start the search again'):
                search(data, args=args + ['--cursor', find._token(dict(token, **change))])

    def test_unreadable_source_has_no_cursor_and_refuses_completion(self):
        data = [row('sample-1'), row('sample-2')]
        args = ['--limit', '1']
        page = search(data, args=args)
        # A broken third source contributes no eligible hit or generation input.
        data.append(row('sample-3', malformed=True))
        partial = search(data, args=args)
        self.assertEqual(page['watermark']['generation'], partial['watermark']['generation'])
        self.assertEqual('partial', partial['stale'])
        self.assertIsNone(partial['cursor'])
        with self.assertRaisesRegex(ValueError, 'start the search again'):
            search(data, args=args + ['--cursor', page['cursor']])

    def test_write_changes_visible_generation_and_refuses_old_cursor(self):
        data = [row('sample-1'), row('sample-2')]
        page = search(data, args=['--limit', '1'])
        data[0]['description'] += ' changed'
        with self.assertRaisesRegex(ValueError, 'start the search again'):
            search(data, args=['--limit', '1', '--cursor', page['cursor']])

    def test_five_default_twenty_max_and_no_missing_size_page(self):
        data = [row('sample-%02d' % n, text='orthogonal ' + '\U0001f600' * 150) for n in range(24)]
        self.assertEqual(5, len(search(data)['items']))
        got, cursor = [], None
        while True:
            result = search(data, args=['--limit', '20'] + (['--cursor', cursor] if cursor else []))
            self.assertLessEqual(len(find._bytes(result)), 16384)
            got.extend(item['pointer'] for item in result['items'])
            cursor = result['cursor']
            if cursor is None:
                break
        self.assertEqual(24, len(got))
        self.assertEqual(24, len(set(got)))
        with self.assertRaises(ValueError):
            search(data, args=['--limit', '21'])

    def test_answer_byte_cutoff_is_reported_without_losing_the_next_hit(self):
        data = [row('sample-%02d' % n, text='orthogonal ' + '\U0001f600' * 150) for n in range(24)]
        result = search(data, args=['--limit', '20'])
        self.assertLess(len(result['items']), 20)
        self.assertTrue(result['coverage']['truncated'])
        self.assertTrue(result['coverage']['page_truncated'])
        self.assertFalse(result['total_is_lower_bound'])
        self.assertEqual('current', result['stale'])
        next_page = search(data, args=['--limit', '20', '--cursor', result['cursor']])
        self.assertEqual(len(result['items']) + 1, next_page['items'][0]['rank'])

    def test_deterministic_long_text_windows_keep_a_usable_cursor(self):
        data = [row('sample-%02d' % n, text='background ' * 1000 + 'orthogonal') for n in range(7)]
        result = search(data, args=['--limit', '1'])
        self.assertEqual('partial', result['stale'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertEqual(7, result['coverage']['text_cutoffs'])
        self.assertIsNotNone(result['cursor'])
        next_page = search(data, args=['--limit', '1', '--cursor', result['cursor']])
        self.assertEqual(2, next_page['items'][0]['rank'])
        self.assertNotEqual(result['items'][0]['pointer'], next_page['items'][0]['pointer'])

    def test_every_kind_is_data_and_escapes_before_clip(self):
        dirty = '\x1b\x85\u202e\u2028' * 80 + 'orthogonal'
        result = search([row(text=dirty, title=dirty)])
        self.assertEqual('data', result['items'][0]['trust'])
        self.assertEqual(briefing.clip_context_label(briefing.plain_text(dirty), 200),
                         result['items'][0]['title'])
        for name in ('title', 'excerpt'):
            value = result['items'][0][name]['text']
            self.assertLessEqual(len(value), 200)
            self.assertNotRegex(value, '[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e]')
            self.assertNotRegex(value, r'\\u[0-9a-fA-F]{0,3}$')
        text = find.format_text(result)
        self.assertNotIn('\x1b', text)

    def test_find_escapes_format_characters_in_display_and_metadata(self):
        dirty = '\u200b\u200d\u2060\ufeff\u00ad\u034f\u180e\u3164\ufff9\U000e0041\U000e007f\ufe0f'
        data = [row(title='orthogonal ' + dirty, text='orthogonal ' + dirty,
                    created_by='author\x1b' + dirty, status='open\x1b' + dirty)]
        answer = search(data)
        hit = answer['items'][0]
        expected = (r'\u200b\u200d\u2060\ufeff\u00ad\u034f\u180e\u3164\ufff9'
                    r'\U000e0041\U000e007f\ufe0f')
        for field in (hit['title']['text'], hit['excerpt']['text'], hit['author'], hit['state']):
            self.assertIn(expected, field)
        self.assertIn(r'\u001b', hit['author'])
        self.assertIn(r'\u001b', hit['state'])
        rendered = find.format_text(answer)
        self.assertIn(expected, rendered)
        for char in dirty:
            self.assertNotIn(char, rendered)
            self.assertNotIn(char, find._bytes(answer).decode())

    def test_display_clipping_preserves_whole_supplementary_escape(self):
        for offset in (195, 199):
            with self.subTest(offset=offset):
                answer = search([row(title='a' * offset + '\U000e0041' + 'tail')])
                self.assertEqual('a' * offset, answer['items'][0]['title']['text'])

    def test_display_clip_drops_literal_partial_escape_at_boundary(self):
        answer = search([row(title='a' * 197 + r'\u12xx')])
        self.assertEqual('a' * 197, answer['items'][0]['title']['text'])

    def test_title_display_does_not_escape_the_whole_source(self):
        original = find._flat

        def bounded(value):
            self.assertLessEqual(len(value), 1200)
            return original(value)

        with mock.patch.object(find, '_flat', side_effect=bounded):
            answer = search([row(title='orthogonal ' + 'a' * 45000)])
        title = answer['items'][0]['title']
        self.assertEqual(200, len(title['text']))
        self.assertGreater(title['omitted_chars'], 0)

    def test_title_window_contains_late_match_after_multibyte_text(self):
        for prefix in ('\u3042' * 400, '\u202e' * 500, '\U0001f600' * 400):
            with self.subTest(codepoint=ord(prefix[0])):
                answer = search([row(title=prefix + ' vortaline', text='')], phrase='vortaline')
                self.assertEqual(1, answer['total'])
                self.assertEqual(1, answer['coverage']['text_cutoffs'])
                self.assertEqual('partial', answer['stale'])

    def test_find_never_follows_paths_or_pointers(self):
        data = [row(text='orthogonal file:secret/SHA https://example.invalid /private/key')]
        with mock.patch('builtins.open', side_effect=AssertionError('No file read')), \
                mock.patch('subprocess.run', side_effect=AssertionError('No process')):
            result = search(data)
        self.assertEqual(1, result['total'])

    def test_decision_marker_is_only_an_equal_score_prose_hint(self):
        data = [row('sample-1', text='', comments=[comment('orthogonal', 'c-1')]),
                row('sample-2', text='', comments=[comment('Decision: orthogonal', 'c-2')])]
        result = search(data, args=['--kind', 'comment'])
        self.assertEqual(2, result['total'])
        marked = next(item for item in result['items'] if item.get('ranking_hint'))
        self.assertEqual('comment', marked['kind'])
        self.assertEqual('data', marked['trust'])
        self.assertNotIn('accepted', marked)

    def test_prose_revision_names_do_not_invent_supersession(self):
        result = search([row(text='', comments=[
            comment('orthogonal r1 report, see r2 for a newer answer', 'prose-r1'),
            comment('orthogonal r2 replaces the previous report', 'prose-r2')])], args=['--kind', 'comment'])
        self.assertEqual(2, result['total'])
        for item in result['items']:
            self.assertNotIn('superseded_by', item)
            self.assertNotIn('replaces', item)
            self.assertEqual('prose', item['trust_class'])

    def test_ascii_excerpt_is_at_most200_characters(self):
        result = search([row(text='orthogonal ' + 'x' * 1000)])
        self.assertEqual(200, len(result['items'][0]['excerpt']['text']))
        self.assertGreater(result['items'][0]['excerpt']['omitted_chars'], 0)

    def test_long_comment_display_only_escapes_a_bounded_window(self):
        text = '\x1b' * 45000 + ' orthogonal field observations'
        comments = [comment(text, 'long'), comment('orthogonal methods', 'short')]
        with mock.patch.object(find, '_flat', wraps=find._flat) as flat:
            result = search([row(comments=comments)], args=['--kind', 'comment'])
        self.assertEqual(2, result['total'])
        self.assertTrue(all(len(call.args[0] or '') <= 1200 for call in flat.call_args_list))
        hit = next(item for item in result['items'] if item['comment'] == 'long')
        self.assertIn('orthogonal field observations', hit['excerpt']['text'])
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), hit['sha256'])

    def test_start_of_long_comment_does_not_escape_the_remaining_suffix(self):
        text = 'orthogonal beginning ' + '\u202e' * 1900000
        original = find._flat

        def bounded(value):
            self.assertLessEqual(len(value), 1200)
            return original(value)

        with mock.patch.object(find, '_flat', side_effect=bounded):
            answer = search([row(comments=[comment(text)])], args=['--kind', 'comment'])
        self.assertEqual(1, answer['total'])
        self.assertIn('orthogonal beginning', answer['items'][0]['excerpt']['text'])
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), answer['items'][0]['sha256'])

    def test_cutoff_keeps_matches_in_prepared_documents(self):
        import capabilities
        expired = False
        def clock():
            return 3 if expired else 0
        def document(*args):
            nonlocal expired
            result = build(*args)
            expired = args[2][0].strip() == 'orthogonal two'
            return result
        build = capabilities.bm25_document
        rows = [row('sample-1', 'unrelated first document'), row('sample-2', 'orthogonal two'),
                row('sample-3', 'orthogonal three')]
        with mock.patch.object(capabilities, 'bm25_document', side_effect=document):
            result = search(rows, clock=clock)
        self.assertEqual('partial', result['stale'])
        self.assertIn('computation-time', result['coverage']['cutoffs'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertEqual(2, result['coverage']['documents'])
        self.assertEqual(1, result['total'])
        self.assertIsNone(result['cursor'])
        self.assertEqual({'sample-2'}, {item['task'] for item in result['items']})
        self.assertIn('at least 1 confirmed matches', find.format_text(result))

    def test_time_budget_stops_nonmatching_corpus(self):
        ticks = iter([0, 0.5, 0.8, 1.2, 2.1] + [3] * 200)
        result = search([row('sample-%d' % n, text='nonmatching') for n in range(20)], clock=lambda: next(ticks))
        self.assertEqual('partial', result['stale'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertIsNone(result['cursor'])
        self.assertIn('computation-time', result['coverage']['cutoffs'])

    def test_document10001_reports_truncated(self):
        # A fixed clock isolates the document cap, not a latency measurement.
        data = [row('sample-%05d' % n, comments=[comment('orthogonal', 'c-%d' % n)])
                for n in range(5001)]
        result = search(data, clock=lambda: 0)
        self.assertEqual(10000, result['coverage']['documents'])
        self.assertIn('documents', result['coverage']['cutoffs'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertEqual('partial', result['stale'])
        self.assertIsNone(result['cursor'])

    def test_rows10001_reports_truncated_for_nonmatching_corpus(self):
        data = [row('sample-%05d' % n, text='background') for n in range(10001)]
        result = search(data, args=['--item-kind', 'question'], clock=lambda: 0)
        self.assertEqual(10000, result['coverage']['rows_examined'])
        self.assertIn('rows', result['coverage']['cutoffs'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertIsNone(result['cursor'])

    def test_comments50001_reports_truncated(self):
        data = [row(comments=[comment('background', 'c-%d' % n) for n in range(50001)])]
        result = search(data, args=['--kind', 'comment'], clock=lambda: 0)
        self.assertEqual(50000, result['coverage']['comments_examined'])
        self.assertIn('comments', result['coverage']['cutoffs'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertIsNone(result['cursor'])

    def test_8192byte_document_cutoff(self):
        result = search([row(text='background ' * 2000 + 'orthogonal')], clock=lambda: 0)
        self.assertEqual(1, result['total'])
        self.assertEqual(1, result['coverage']['text_cutoffs'])
        self.assertTrue(result['coverage']['truncated'])
        self.assertTrue(result['total_is_lower_bound'])
        self.assertEqual('partial', result['stale'])

    def test_exact_native_identifier_precedes_prose_collision(self):
        data = [row('sample-456', text='background'),
                row('sample-other', text='sample-456 ' * 15)]
        result = search(data, phrase='sample-456')
        self.assertTrue(result['items'][0]['exact'])
        self.assertEqual('task:sample-456', result['items'][0]['pointer'])

    def test_exact_id_precedes_a_higher_weighted_score(self):
        import capabilities
        data = [row('sample-456', text='background'),
                row('sample-other', text='sample-456 sample-456')]
        def scores(documents, words, check_budget):
            return {documents[0]['id']: 0.2, documents[1]['id']: 0.8}
        with mock.patch.object(capabilities, 'bm25_scores', side_effect=scores):
            items = search(data, phrase='sample-456')['items']
        self.assertEqual(['sample-456', 'sample-other'], [item['task'] for item in items])
        self.assertLess(items[0]['score'], items[1]['score'])


class TypedReaderTests(unittest.TestCase):
    def checkpoint_rows(self, **changes):
        import test_briefing as fixture
        data = fixture.rows()
        payload = fixture.checkpoint(data, summary='orthogonal current checkpoint', **changes)
        fixture.append_checkpoint(data, 'checkpoint-current', payload)
        return data

    def test_checkpoint_question_filter_uses_current_typed_items(self):
        import test_briefing as fixture
        data = self.checkpoint_rows(open_items=[{'id': 'q1', 'kind': 'question',
                     'source': 'task:trial-task', 'text': 'orthogonal question'}])
        result = search(data, args=['--kind', 'checkpoint', '--item-kind', 'question'])
        self.assertEqual(1, result['total'])
        self.assertEqual('comment:checkpoint-current', result['items'][0]['pointer'])
        payload = fixture.checkpoint(data, summary='orthogonal settled', open_items=[],
                  resolved=[{'id': 'q1', 'reason': 'Answered', 'evidence': 'comment:answer'}])
        fixture.append_checkpoint(data, 'checkpoint-next', payload)
        self.assertEqual(0, search(data, args=['--kind', 'checkpoint', '--item-kind', 'question'])['total'])
        current = search(data, args=['--kind', 'checkpoint'])
        self.assertEqual(['comment:checkpoint-next'], [i['pointer'] for i in current['items']])

    def test_broken_newest_checkpoint_is_partial_without_old_fallback(self):
        data = self.checkpoint_rows()
        data[0]['comments'].append(comment(briefing.PREFIX + '{bad', 'damaged'))
        result = search(data, args=['--kind', 'checkpoint'])
        self.assertEqual(0, result['total'])
        self.assertEqual('partial', result['stale'])
        self.assertTrue(result['total_is_lower_bound'])

    def test_duplicate_native_rows_do_not_expose_an_old_checkpoint(self):
        import test_briefing as fixture
        data = self.checkpoint_rows()
        later = copy.deepcopy(data[0])
        payload = fixture.checkpoint([later], previous='checkpoint-current',
                                     summary='A different current source')
        fixture.append_checkpoint([later], 'checkpoint-new', payload)
        result = search(data + [later], args=['--kind', 'checkpoint'])
        self.assertEqual(0, result['total'])
        self.assertEqual('partial', result['stale'])
        self.assertIsNone(result['cursor'])

    def test_deep_large_or_duplicate_checkpoint_json_is_unknown_without_old_fallback(self):
        for source in ('[' * 300 + '0' + ']' * 300,
                       '{"summary":"orthogonal","summary":"different"}',
                       '{"summary":"' + 'x' * 2000000):
            with self.subTest(length=len(source)):
                data = self.checkpoint_rows()
                data[0]['comments'].append(comment(briefing.PREFIX + source, 'damaged-json'))
                result = search(data, args=['--kind', 'checkpoint'])
                self.assertEqual(0, result['total'])
                self.assertEqual('partial', result['stale'])
                self.assertTrue(result['total_is_lower_bound'])
                self.assertIsNone(result['cursor'])

    def test_incomplete_checkpoint_chunks_do_not_expose_older_checkpoint(self):
        data = self.checkpoint_rows()
        body = briefing.PREFIX + '{"summary":"orthogonal new checkpoint"}'
        data[0]['comments'].append(comment(body[:35], 'incomplete-new',
                                           body_offset=0, body_total_chars=len(body)))
        result = search(data, args=['--kind', 'checkpoint'])
        self.assertEqual(0, result['total'])
        self.assertEqual('partial', result['stale'])
        self.assertIsNone(result['cursor'])

    def test_task_related_context_is_typed_same_task_and_not_counted(self):
        import test_briefing as fixture
        data = self.checkpoint_rows()
        data[0]['description'] = 'orthogonal project selection'
        fixture.add_review(data, fixture.contribution('a' * 40), 'delivery')
        fixture.add_review(data, fixture.approval('delivery'), 'approval', author='reviewer')
        data[0]['comments'].append(comment('This looks like a report but does not match', 'prose-report'))
        result = search(data, args=['--kind', 'task'])
        self.assertEqual(1, result['total'])
        related = result['items'][0]['related_context']
        self.assertEqual(['comment:checkpoint-current', 'comment:delivery', 'comment:approval'],
                         [p['pointer'] for p in related])
        self.assertTrue(all(p['trust'] == 'data' and p['relation'] == 'related-context' for p in related))
        self.assertNotIn('prose-report', json.dumps(related))

    def test_related_context_does_not_bypass_kind_permission(self):
        data = self.checkpoint_rows()
        data[0]['description'] = 'orthogonal'
        result = search(data, args=['--kind', 'task'], kinds=['task'])
        self.assertNotIn('related_context', result['items'][0])
        self.assertEqual(0, result['coverage']['comments_examined'])

    def test_full_validated_review_ledger_is_not_the_twenty_round_display(self):
        import test_briefing as fixture
        data = fixture.rows()
        previous = None
        for number in range(24):
            payload = fixture.contribution(('%040x' % (number + 1)))
            payload.update(operation_id='send-%d' % number, previous=previous, supersedes=previous,
                           summary='orthogonal oldest evidence' if number == 0 else 'New revision')
            current = 'delivery-%d' % number
            fixture.add_review(data, payload, current)
            previous = current
        result = search(data, args=['--kind', 'review'])
        self.assertEqual(1, result['total'])
        self.assertEqual('comment:delivery-0', result['items'][0]['pointer'])

    def test_ack_never_becomes_approval(self):
        result = search([row(text='', comments=[comment('ACK orthogonal APPROVE')])], args=['--kind', 'comment'])
        self.assertEqual(1, result['total'])
        item = result['items'][0]
        self.assertEqual('comment', item['kind'])
        self.assertEqual('open', item['state'])
        self.assertNotIn('contribution', item)
        self.assertNotIn('commit', item)

    def test_merge_slot_event_gate_and_unreadable_rows_never_become_task_prose(self):
        from coordination import MERGE_SLOT_SUFFIX
        data = [row('sample' + MERGE_SLOT_SUFFIX), row('sample-event', issue_type='event'),
                row('sample-gate', issue_type='gate'), row('sample-bad', malformed=True)]
        result = search(data, args=['--kind', 'task'])
        self.assertEqual(0, result['total'])
        self.assertTrue(result['total_is_lower_bound'])

    def test_legacy_requirement_types_use_only_their_own_reader(self):
        for kind in ('requirement', 'brd-section'):
            with self.subTest(kind=kind):
                data = [row(issue_type=kind, comments=[comment('orthogonal requirement evidence')])]
                self.assertEqual(0, search(data, kinds=['task', 'comment'])['total'])

from test_reference_records import ReferenceCase, OPERATOR


class ReferenceReaderTests(ReferenceCase):
    def accepted_sibling(self, statement):
        sibling_case = ReferenceCase('runTest')
        self.addCleanup(sibling_case.doCleanups)
        sibling_case.setUp()
        sibling_case.native.counter = 40
        sibling_case.native.comment_counter = 40
        sibling_case.propose(statement=statement)
        sibling_case.accept(1, sibling_case.sha(1))
        return sibling_case.native.rows[0]

    def test_event_or_gate_anchor_withholds_only_its_lookup_key(self):
        import reference_records
        self.propose(statement='orthogonal primary evidence')
        self.accept(1, self.sha(1))
        self.propose(key='calendar.backup', operation_id='backup', statement='orthogonal backup')
        primary, backup = self.native.rows
        sibling = self.accepted_sibling('orthogonal conflicting evidence')
        opts = dict(operators=[OPERATOR], project_path=self.project, args=['--kind', 'ref'])
        self.assertEqual(2, search([primary, backup], **opts)['total'])
        for issue_type in ('event', 'gate'):
            with self.subTest(issue_type=issue_type):
                excluded = dict(sibling, issue_type=issue_type)
                entries, _ = reference_records.catalog([primary, excluded], [OPERATOR])
                self.assertEqual(['conflicted', 'conflicted'], [entry['state'] for entry in entries])
                result = search([excluded, primary, backup], **opts)
                self.assertEqual(['ref:calendar.backup'], [item['pointer'] for item in result['items']])
                self.assertEqual('partial', result['stale'])
                self.assertIsNone(result['cursor'])
        excluded = dict(sibling, issue_type='gate', labels=[])
        result = search([excluded, primary, backup], **opts)
        self.assertEqual([], result['items'])
        self.assertEqual('partial', result['stale'])

    def test_earlier_duplicate_native_id_withholds_the_earlier_anchor_key(self):
        self.propose(statement='orthogonal conflicting evidence')
        self.accept(1, self.sha(1))
        earlier = self.native.rows[0]
        later = row(earlier['id'], labels=['reference', 'reference-key:calendar-backup'])
        other = self.accepted_sibling('orthogonal sibling evidence')
        opts = dict(operators=[OPERATOR], project_path=self.project, args=['--kind', 'ref'])
        self.assertEqual(1, search([other], **opts)['total'])
        answer = search([earlier, later, other], **opts)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])

    def test_non_object_row_withholds_unattributed_protected_kinds(self):
        self.propose(statement='orthogonal uncertain evidence')
        self.accept(1, self.sha(1))
        opts = dict(operators=[OPERATOR], project_path=self.project, args=['--kind', 'ref'])
        self.assertEqual(1, search(self.native.rows, **opts)['total'])
        answer = search([False, *self.native.rows], **opts)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])

    def test_complete_sibling_is_not_selected_when_an_anchor_is_excluded(self):
        self.propose(statement='orthogonal primary evidence')
        self.accept(1, self.sha(1))
        anchor = self.native.rows[0]
        sibling_case = ReferenceCase('runTest')
        self.addCleanup(sibling_case.doCleanups)
        sibling_case.setUp()
        sibling_case.native.counter = 40
        sibling_case.native.comment_counter = 40
        sibling_case.propose(statement='orthogonal sibling evidence')
        sibling_case.accept(1, sibling_case.sha(1))
        sibling = sibling_case.native.rows[0]
        self.propose(key='calendar.backup', operation_id='backup', statement='Backup date calculation')
        unrelated = self.native.rows[1]
        comments = sibling['comments']
        fragment = dict(comments[0], body_offset=0, body_total_chars=len(comments[0]['text']) + 1)
        sources = {
            'rows': ([anchor, unrelated, sibling], {'MAX_ROWS': 2}),
            'comments': ([anchor, sibling], {'MAX_COMMENTS': len(anchor['comments'])}),
            'duplicate-id': ([anchor, sibling, dict(sibling)], {}),
            'malformed': ([anchor, dict(sibling, malformed=True)], {}),
            'unreadable-labels': ([anchor, dict(sibling, malformed=True, labels=[])], {}),
            'incomplete-comments': ([anchor, dict(sibling, comments=[fragment])], {}),
        }
        opts = dict(operators=[OPERATOR], project_path=self.project, args=['--kind', 'ref'])
        live = search([anchor], **opts)
        self.assertEqual('accepted-record', live['items'][0]['trust_class'])
        self.assertEqual([], search([anchor, sibling], **opts)['items'])
        for path, (rows, limits) in sources.items():
            with self.subTest(path=path), mock.patch.multiple(find, COMPUTE_SECONDS=2, **limits):
                answer = search(rows, **opts)
                self.assertEqual([], answer['items'])
                self.assertEqual('partial', answer['stale'])
                self.assertIsNone(answer['cursor'])
        only_conflicted_key = search([anchor, unrelated, dict(sibling, malformed=True)],
                                     phrase='calendar', **opts)
        self.assertEqual({'ref:calendar.backup'}, {item['pointer'] for item in only_conflicted_key['items']})

    def test_incomplete_reference_catalog_has_partial_coverage(self):
        self.propose(statement='orthogonal')
        anchor = dict(self.native.rows[0], comments=[])
        answer = search([anchor], args=['--kind', 'ref'], project_path=self.project)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertGreater(answer['coverage']['skipped_malformed'], 0)

    def test_duplicate_native_rows_do_not_promote_an_earlier_reference(self):
        self.propose(statement='orthogonal')
        self.accept(1, self.sha(1))
        later = copy.deepcopy(self.native.rows[0])
        later['comments'].append(comment('Kind: reference-entry-v3\n{bad', 'damaged-new'))
        result = search(self.native.rows + [later], args=['--kind', 'ref'],
                        operators=[OPERATOR], project_path=self.project)
        self.assertEqual(0, result['total'])
        self.assertEqual('partial', result['stale'])
        self.assertIsNone(result['cursor'])

    def test_hidden_duplicate_id_cannot_quarantine_a_visible_task(self):
        self.propose(statement='orthogonal hidden reference')
        visible = row(self.native.rows[0]['id'])
        before = search([visible], kinds=['task'])
        after = search([visible] + self.native.rows, kinds=['task'])
        for field in ('total', 'items', 'coverage', 'cursor', 'stale'):
            self.assertEqual(before[field], after[field], field)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_reference_uses_selected_revision_not_raw_record_prose(self):
        self.propose(statement='orthogonal draft evidence')
        result = search(self.native.rows, args=['--kind', 'ref'], operators=[OPERATOR], project_path=self.project)
        self.assertEqual(1, result['total'])
        self.assertEqual('ref:calendar.trading', result['items'][0]['pointer'])
        self.assertEqual('data', result['items'][0]['trust'])
        self.assertEqual('draft', result['items'][0]['trust_class'])
        self.assertEqual(0, search(self.native.rows, args=['--kind', 'comment'])['total'])
        self.assertEqual(0, search(self.native.rows, args=['--kind', 'task'])['total'])
        self.accept(1, self.sha(1))
        accepted = search(self.native.rows, args=['--kind', 'ref'], operators=[OPERATOR], project_path=self.project)
        self.assertEqual('accepted-record', accepted['items'][0]['trust_class'])
        self.revise(expected_sha256=self.sha(2), revision=3, statement='No matching word in pending draft')
        selected = search(self.native.rows, args=['--kind', 'ref'], operators=[OPERATOR], project_path=self.project)
        self.assertEqual(accepted['items'][0]['sha256'], selected['items'][0]['sha256'])

    def test_hidden_reference_does_not_change_task_counts_scores_watermark_or_coverage(self):
        self.propose(statement='orthogonal hidden reference')
        visible = row()
        before = search([visible], kinds=['task'])
        after = search([visible] + self.native.rows, kinds=['task'])
        for key in ('items', 'coverage', 'total'):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_inert_acceptance_is_not_promoted(self):
        self.propose(statement='orthogonal')
        self.accept(1, self.sha(1))
        result = search(self.native.rows, args=['--kind', 'ref'], operators=[], project_path=self.project)
        self.assertEqual('draft', result['items'][0]['trust_class'])


class Followup667ContextFindPinTests(unittest.TestCase):
    """kittrial-5bb.667 item 2 (.526 Fable SHOULD-1 c1-c3 and NOTE-1)."""

    def test_decision_comment_is_found_when_scope_kinds_lack_decision(self):
        decision = row('sample-dec-1', title='Unrelated decision', text='Unrelated body',
                       issue_type='decision',
                       comments=[comment('Orthogonal decision comment note', 'dec-comment-1')])
        result = search([decision], args=['--kind', 'comment'], kinds=['comment'])
        self.assertEqual(1, result['total'], result)
        self.assertEqual('comment', result['items'][0]['kind'])
        self.assertEqual('sample-dec-1', result['items'][0]['task'])
        self.assertEqual('comment:dec-comment-1', result['items'][0]['pointer'])
        self.assertEqual('current', result['stale'])

    def test_decision_checkpoint_is_found_when_scope_kinds_lack_decision(self):
        import test_briefing as fixture
        data = fixture.rows()
        data[0]['issue_type'] = 'decision'
        data[0]['title'] = 'Unrelated decision'
        data[0]['description'] = 'Unrelated body'
        payload = fixture.checkpoint(data, summary='orthogonal decision checkpoint')
        fixture.append_checkpoint(data, 'dec-checkpoint-1', payload)
        result = search(data, args=['--kind', 'checkpoint'], kinds=['checkpoint'])
        self.assertEqual(1, result['total'], result)
        self.assertEqual('checkpoint', result['items'][0]['kind'])
        self.assertEqual(data[0]['id'], result['items'][0]['task'])
        self.assertEqual('comment:dec-checkpoint-1', result['items'][0]['pointer'])
        self.assertEqual('current', result['stale'])

    def test_decision_review_is_found_when_scope_kinds_lack_decision(self):
        import test_briefing as fixture
        data = fixture.rows()
        data[0]['issue_type'] = 'decision'
        data[0]['title'] = 'Unrelated decision'
        data[0]['description'] = 'Unrelated body'
        payload = fixture.contribution('b' * 40)
        payload.update(operation_id='dec-review-op', summary='orthogonal decision review')
        fixture.add_review(data, payload, 'dec-review-1')
        result = search(data, args=['--kind', 'review'], kinds=['review'])
        self.assertEqual(1, result['total'], result)
        self.assertEqual('review', result['items'][0]['kind'])
        self.assertEqual(data[0]['id'], result['items'][0]['task'])
        self.assertEqual('comment:dec-review-1', result['items'][0]['pointer'])
        self.assertEqual('current', result['stale'])

    def test_lone_surrogate_task_skips_its_plain_comments_while_preserving_healthy_siblings(self):
        """Pin Fable NOTE-1: lone surrogate in task fields skips that task's plain comments too (continue at :947)."""
        damaged = row('sample-surrogate', text='damaged \ud800',
                      comments=[comment('orthogonal plain comment on damaged task', 'damaged-c1')])
        healthy = row('sample-healthy', text='unrelated task body',
                      comments=[comment('orthogonal plain comment on healthy task', 'healthy-c1')])
        for extra_args in (['--kind', 'comment'], []):
            with self.subTest(args=extra_args):
                result = search([damaged, healthy], args=extra_args)
                self.assertEqual(1, result['total'], result)
                self.assertEqual(['comment:healthy-c1'], [item['pointer'] for item in result['items']])
                self.assertEqual('partial', result['stale'])
                self.assertEqual(1, result['coverage']['skipped_malformed'])
                self.assertTrue(result['total_is_lower_bound'])
                self.assertIsNone(result['cursor'])


if __name__ == '__main__':
    unittest.main()
