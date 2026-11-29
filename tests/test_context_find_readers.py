"""Every corpus kind uses its real reader and an escaped data envelope."""
import hashlib
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_context_find as fixture
import context_find as find


UPDATED = '2026-03-02T01:02:03Z'
DIRTY = 'orthogonal \x1b\x85\u202e\u2028' + '\x1b\u202e' * 20


class ReaderEnvelopeTests(unittest.TestCase):
    def own_case(self, cls):
        case = cls('runTest')
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def visible_and_denied(self, kind, rows, **kwargs):
        answer = fixture.search(rows, args=['--kind', kind], **kwargs)
        narrower = [name for name in find.KINDS if name != kind]
        before = fixture.search([], args=['--kind', kind], kinds=narrower, **kwargs)
        after = fixture.search(rows, args=['--kind', kind], kinds=narrower, **kwargs)
        for field in ('total', 'items', 'coverage', 'cursor', 'stale'):
            self.assertEqual(before[field], after[field], (kind, field))
        self.assertEqual(0, after['total'])
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])
        return answer

    def assert_data(self, kind, answer, native_body=None, updated=None):
        self.assertEqual(1, answer['total'], (kind, answer))
        item = answer['items'][0]
        self.assertEqual(kind, item['kind'])
        self.assertEqual('data', item['trust'])
        for field in ('title', 'excerpt'):
            text = item[field]['text']
            self.assertLessEqual(len(text), 200, (kind, field))
            self.assertNotRegex(text, '[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]')
            self.assertNotRegex(text, r'\\u[0-9a-fA-F]{0,3}$')
        rendered = find.format_text(answer)
        self.assertNotRegex(rendered, '[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e]')
        if native_body is not None:
            self.assertEqual(hashlib.sha256(native_body.encode()).hexdigest(), item['sha256'])
        if updated is not None:
            self.assertEqual(updated, item['updated_at'])
        return item

    def stamp(self, rows):
        for row in rows:
            for comment in row.get('comments') or []:
                comment['created_at'] = '2026-01-02T03:04:05Z'
                comment['updated_at'] = UPDATED

    def test_all_eight_kinds_use_escaped_data_and_source_metadata(self):
        import test_reference_records as refs
        import test_capability_records as caps
        import test_requirement_records as requirements
        import test_briefing as checkpoints
        import requirement_http
        import decision_attest

        task = fixture.row(title=DIRTY, text=DIRTY)
        self.assert_data('task', self.visible_and_denied('task', [task]), updated=task['updated_at'])
        ordinary = fixture.comment(DIRTY, updated_at=UPDATED)
        self.assert_data('comment', self.visible_and_denied('comment',
                         [fixture.row(text='', comments=[ordinary])]), DIRTY, UPDATED)

        ref = self.own_case(refs.ReferenceCase)
        ref.propose(title=DIRTY, statement=DIRTY, owner='person:refowner')
        self.stamp(ref.native.rows)
        item = self.assert_data('ref', self.visible_and_denied('ref', ref.native.rows,
                                operators=[refs.OPERATOR], project_path=ref.project),
                                ref.native.rows[0]['comments'][0]['text'], UPDATED)
        self.assertEqual('person:refowner', item['owner'])

        cap = self.own_case(caps.CapabilityCase)
        cap.propose(name=DIRTY, summary=DIRTY, owner='person:capowner')
        self.stamp(cap.native.rows)
        item = self.assert_data('cap', self.visible_and_denied('cap', cap.native.rows,
                                operators=[refs.OPERATOR], project_path=cap.project),
                                cap.native.rows[0]['comments'][0]['text'], UPDATED)
        self.assertEqual('person:capowner', item['owner'])

        req = self.own_case(requirements.RequirementRecordTests)
        req.apply(req.draft(title=DIRTY, description=DIRTY))
        self.stamp(req.native.rows)
        def served_requirements(rows, check):
            return requirement_http.read_snapshot(req.project, fixture.PROJECT, ['list'], rows,
                                                  req.native, [refs.OPERATOR], check_budget=check)
        selected = next(row for row in req.native.rows if requirement_http.is_requirement_row(row))
        before = list(req.native.writes())
        self.assert_data('requirement', self.visible_and_denied('requirement', req.native.rows,
                         project_path=req.project, requirement_reader=served_requirements),
                         selected['comments'][0]['text'], UPDATED)
        self.assertEqual(before, req.native.writes())

        rows = checkpoints.rows()
        payload = checkpoints.checkpoint(rows, summary=DIRTY)
        checkpoints.append_checkpoint(rows, 'current-checkpoint', payload)
        self.stamp(rows)
        self.assert_data('checkpoint', self.visible_and_denied('checkpoint', rows),
                         rows[0]['comments'][-1]['text'], UPDATED)

        rows = checkpoints.rows()
        payload = checkpoints.contribution('a' * 40)
        payload['summary'] = DIRTY
        checkpoints.add_review(rows, payload, 'current-contribution')
        self.stamp(rows)
        self.assert_data('review', self.visible_and_denied('review', rows),
                         rows[0]['comments'][-1]['text'], UPDATED)

        with tempfile.TemporaryDirectory() as root:
            decision = fixture.row(issue_type='decision', title=DIRTY, text=DIRTY)
            def served_decision(row):
                return decision_attest.read_answer(row, fixture.PROJECT, {}, [], Path(root))
            self.assert_data('decision', self.visible_and_denied('decision', [decision],
                             decision_reader=served_decision), updated=decision['updated_at'])

    def retired_capability(self):
        import test_capability_records as caps
        cap = self.own_case(caps.RetireTests)
        cap.native.actor = caps.OPERATOR
        for key, name, operation in [('a.old', 'orthogonal old', 'old'), ('a.new', 'orthogonal new', 'new')]:
            payload = caps.entry(operation='draft', operation_id=operation, key=key, name=name,
                                 acceptance_state='accepted', acceptance=caps.acceptance())
            caps.cr.apply_native(payload, caps.OPERATOR, cap.native, cap.project,
                                 operator=True, operators=[caps.OPERATOR])
        cap.retire('a.old', 'a.new', 1)
        return cap

    def test_capability_supersession_uses_the_current_own_reader_state(self):
        import test_capability_records as caps
        cap = self.retired_capability()
        live = fixture.search(cap.native.rows, args=['--kind', 'cap'],
                              operators=[caps.OPERATOR], project_path=cap.project)
        selected = {item['pointer']: item for item in live['items']}
        self.assertEqual('superseded', selected['cap:a.old']['state'])
        self.assertEqual('cap:a.new', selected['cap:a.old']['superseded_by'])
        self.assertEqual(['cap:a.old'], selected['cap:a.new']['replaces'])
        inert = fixture.search(cap.native.rows, args=['--kind', 'cap'], operators=[], project_path=cap.project)
        selected = {item['pointer']: item for item in inert['items']}
        # This kind's own reader marks the unprovable retired ledger malformed;
        # it does not fall back to its formerly accepted content or retirement.
        self.assertNotIn('cap:a.old', selected)
        self.assertTrue(inert['total_is_lower_bound'])
        self.assertTrue(all('replaces' not in item and 'superseded_by' not in item
                            for item in selected.values()))

    def test_incomplete_capability_cannot_fall_back_to_accepted_prefix(self):
        import test_capability_records as caps
        cap = self.retired_capability()
        old = cap.native.row(cap.read('get', 'a.old')['native_id'])
        comments = old['comments']
        self.assertEqual(4, len(comments))
        contradictory = [dict(comment, text=comment['text'] + ' ') for comment in comments[2:]]
        rows = [dict(old, comments=comments + contradictory)]
        for source, cap_size in ((rows, find.MAX_COMMENTS), ([old], 2)):
            with self.subTest(cap_size=cap_size), mock.patch.object(find, 'MAX_COMMENTS', cap_size):
                answer = fixture.search(source, args=['--kind', 'cap'],
                                        operators=[caps.OPERATOR], project_path=cap.project)
                self.assertEqual('partial', answer['stale'])
                self.assertEqual([], answer['items'])

    def test_incomplete_capability_sibling_withholds_its_key_and_replacement(self):
        import test_capability_records as caps
        cap = self.retired_capability()
        old = cap.native.row(cap.read('get', 'a.old')['native_id'])
        opts = dict(args=['--kind', 'cap'], operators=[caps.OPERATOR], project_path=cap.project)
        clean = fixture.search(cap.native.rows, **opts)
        self.assertEqual({'cap:a.old', 'cap:a.new'}, {item['pointer'] for item in clean['items']})
        remaining_fragment = fixture.comment('continuation without a header', body_offset=9, body_total_chars=40)
        damaged = dict(old, id='sample-missing-opening', comments=[remaining_fragment])
        answer = fixture.search(cap.native.rows + [damaged], **opts)
        item, = answer['items']
        self.assertEqual('cap:a.new', item['pointer'])
        self.assertNotIn('replaces', item)
        self.assertEqual('partial', answer['stale'])

        # The fragment might be a newer record on an otherwise complete row.
        # It must remain unknown even when the own-kind catalog sees live data.
        incomplete = dict(old, comments=old['comments'] + [remaining_fragment])
        answer = fixture.search([incomplete], **opts)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])

    def test_incomplete_requirement_cannot_fall_back_to_accepted_prefix(self):
        import requirement_http
        import test_requirement_records as requirements
        req = self.own_case(requirements.RequirementRecordTests)
        req.apply(req.draft())
        req.apply(req.accept(description='orthogonal accepted guidance'), operator=True)
        accepted = len(req.native.row('req-1')['comments'])
        req.apply(req.accept(operation_id='op-updated', revision=3,
                             description='orthogonal updated guidance'), operator=True)
        clean = copy.deepcopy([req.native.row('req-1')])
        def served_requirements(rows, check):
            return requirement_http.read_snapshot(req.project, fixture.PROJECT, ['list'], rows,
                                                  req.native, ['alice'], check_budget=check)
        def find_requirements(rows):
            return fixture.search(rows, args=['--kind', 'requirement'],
                                  project_path=req.project, requirement_reader=served_requirements)
        self.assertEqual({3}, {item['revision'] for item in find_requirements(clean)['items']})
        comments = clean[0]['comments']
        contradictory = [dict(comment, text=comment['text'] + ' ') for comment in comments[accepted:]]
        damaged = [dict(clean[0], comments=comments + contradictory)]
        for source, cap_size in ((damaged, find.MAX_COMMENTS), (clean, accepted)):
            with self.subTest(cap_size=cap_size), mock.patch.object(find, 'MAX_COMMENTS', cap_size):
                answer = find_requirements(source)
                self.assertEqual('partial', answer['stale'])
                self.assertEqual([], answer['items'])

    def test_unreadable_requirement_sibling_with_no_lookup_key_withholds_kind(self):
        import requirement_http
        import test_requirement_records as requirements
        req = self.own_case(requirements.RequirementRecordTests)
        req.apply(req.draft(title='orthogonal evidence'))
        anchor = copy.deepcopy(req.native.row('req-1'))
        damaged = dict(anchor, id='req-2', comments=[None])

        def requirements_reader(rows, check):
            return requirement_http.read_snapshot(req.project, fixture.PROJECT, ['list'], rows,
                                                  req.native, ['alice'], check_budget=check)

        options = dict(args=['--kind', 'requirement'], project_path=req.project,
                       requirement_reader=requirements_reader)
        self.assertEqual(1, fixture.search([anchor], **options)['total'])
        answer = fixture.search([anchor, damaged], **options)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def requirement_sources(self):
        import requirement_http
        import test_requirement_records as requirements
        req = self.own_case(requirements.RequirementRecordTests)
        req.apply(req.draft(title='orthogonal evidence'))
        anchor = copy.deepcopy(req.native.row('req-1'))

        def reader(rows, check):
            return requirement_http.read_snapshot(req.project, fixture.PROJECT, ['list'], rows,
                                                  req.native, ['alice'], check_budget=check)

        return req, anchor, reader

    def test_event_requirement_withholds_the_kind_with_no_lookup_key(self):
        req, anchor, reader = self.requirement_sources()
        options = dict(args=['--kind', 'requirement'], project_path=req.project,
                       requirement_reader=reader)
        self.assertEqual(1, fixture.search([anchor], **options)['total'])
        for sibling in (fixture.row('req-2', issue_type='event', labels=['requirement']),
                        fixture.row('req-2', issue_type='gate', comments=anchor['comments'])):
            with self.subTest(issue_type=sibling['issue_type']):
                answer = fixture.search([sibling, anchor], **options)
                self.assertEqual([], answer['items'])
                self.assertEqual('partial', answer['stale'])
                self.assertIsNone(answer['cursor'])

    def test_unreadable_requirement_reader_item_withholds_the_kind(self):
        req, anchor, reader = self.requirement_sources()
        unreadable = fixture.row('req-2', labels=['requirement'])
        projected = reader([anchor, unreadable], lambda: None)
        self.assertTrue(next(item for item in projected['items'] if item['id'] == 'req-2')['unreadable'])
        options = dict(args=['--kind', 'requirement'], project_path=req.project,
                       requirement_reader=reader)
        self.assertEqual(1, fixture.search([anchor], **options)['total'])
        answer = fixture.search([anchor, unreadable], **options)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])

    def test_duplicate_requirement_keys_withhold_both_readable_anchors(self):
        import test_requirement_records as requirements
        req, anchor, reader = self.requirement_sources()
        second = self.own_case(requirements.RequirementRecordTests)
        second.native.counter = 1
        second.apply(second.draft(title='orthogonal sibling'))
        sibling = second.native.row('req-2')
        block = reader([anchor, sibling], lambda: None)
        self.assertEqual(['R01', 'R01'], [item['current']['key'] for item in block['items']])
        options = dict(args=['--kind', 'requirement'], project_path=req.project,
                       requirement_reader=reader)
        self.assertEqual(1, fixture.search([anchor], **options)['total'])
        answer = fixture.search([anchor, sibling], **options)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])

    def test_incomplete_decision_comments_are_not_read_as_standing(self):
        import decision_attest
        decision = fixture.row(issue_type='decision', comments=[fixture.comment(
            decision_attest.PREFIX + '{', body_offset=0, body_total_chars=500)])
        reader = mock.Mock(return_value=dict(decision, attestation='counts'))
        answer = fixture.search([decision], args=['--kind', 'decision'], decision_reader=reader)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        reader.assert_not_called()

    def test_limited_rows_cannot_prove_decision_standing(self):
        decision = fixture.row(issue_type='decision')
        another = dict(decision, id='sample-2')
        reader = mock.Mock(return_value=dict(decision, attestation='counts'))
        with mock.patch.object(find, 'MAX_ROWS', 1):
            answer = fixture.search([decision, another, dict(decision)],
                                    args=['--kind', 'decision'], decision_reader=reader)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        reader.assert_not_called()

    def test_all_named_invisible_codepoints_escape_in_json_and_text_fields(self):
        import json
        import reference_records
        import test_reference_records as refs
        ref = self.own_case(refs.ReferenceCase)
        ref.propose(statement='orthogonal')
        rows = ref.native.rows
        entries, _ = reference_records.catalog(rows, [refs.OPERATOR])
        codepoints = [0x115f, 0x1160, 0xffa0, 0x17b4, 0x17b5, 0x2800,
                      0x0600, 0x1343f,
                      *range(0x180b, 0x1810), *range(0xe0100, 0xe01f0)]
        for codepoint in codepoints:
            with self.subTest(codepoint=codepoint):
                char = chr(codepoint)
                escaped = (r'\u%04x' if codepoint <= 0xffff else r'\U%08x') % codepoint
                dirty = 'orthogonal-' + char
                entry = dict(entries[0], state=dirty,
                             proposed=dict(entries[0]['proposed'], title=dirty, statement=dirty, owner=dirty))
                rows[0]['comments'][0]['author'] = dirty
                with mock.patch.object(reference_records, 'catalog', return_value=([entry], [])):
                    answer = fixture.search(rows, args=['--kind', 'ref'], operators=[refs.OPERATOR])
                snapshot = find._bytes(answer).decode()
                self.assertNotIn(char, snapshot)
                item, = json.loads(snapshot)['items']
                for value in (item['title']['text'], item['excerpt']['text'],
                              item['author'], item['state'], item['owner']):
                    self.assertIn(escaped, value)
                rendered = find.format_text(answer)
                self.assertNotIn(char, rendered)
                self.assertGreaterEqual(rendered.count(escaped), 5)


if __name__ == '__main__':
    unittest.main()
