"""kittrial-5bb.673 step 3b: the items of a confirmed summary and their decisions, on S1's seams.

The items and their decisions are a room item's lines (``rooms.py``, rounds 5-6: the accept intent
with its nonce, the attempts and the cancel) with an interview's evidence pointer, validated on
write by public ``interview_store`` writers and on read by the guarded parse (C5). The decision
routes take the posts' authority (``interviews.invite`` and the reader check) and the interview's
locks: interview_lock outside store.lock, the tracker write under interview_lock only.

C4 is met by state: items are written only after the completion marker, which only a guest's
confirm writes (step 3c), and a confirm finishes the link. S1 refuses a revoke, a "Not them" and a
re-issue of a finished link, and every decision re-checks, under store.lock in its append's own
section, that the interview is closed with its marker. A "Not them" interview is closed with no
marker, so nothing in it is ever an item. The race tests run a revoke, a "Not them" and a re-issue
inside the tracker write (accept) and between the check and the write (reject, amend, answer): each
is refused 409 and the decision completes.

The member read gains the progress line, the brief warning, the items part, the trust marking, and
never serves an intent's nonce.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_KIT = Path(__file__).resolve().parents[1]
for _entry in (str(_KIT), str(_KIT / 'tests')):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import briefing
import interview_links
import interview_store
import rooms
from http_auth import now_iso
from rooms import Refusal
from test_interview_links_673_s3a import CORA, POINTS, Posting
from test_interview_links_guest import GuestCase
from test_rooms_items_http import ItemsBackend

DRAFTS = [{'kind': 'requirement', 'title': 'Hand-over list', 'text': 'Keep one list for the hand-over.',
           'point': 'Morning hand-over'},
          {'kind': 'decision', 'title': 'Use the desk calendar', 'text': 'Roll holidays by the desk calendar.',
           'point': 'Rates desk tools'},
          {'kind': 'question', 'title': 'Who owns the list?', 'text': 'Nobody said who owns it.',
           'point': 'Morning hand-over'}]
PROVENANCE = 'Desk trader (guest, invited by Cora Lee), confirmed by Cora Lee'
REQ, DEC, QUE = 5, 6, 7          # the item sequences after question, answer, note, summary


class ItemsStoreCase(unittest.TestCase):
    """An interview with a brief, a question, an answer, a note and a summary of three drafts."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / 'north'
        self.project.mkdir()
        self.iid = interview_store.create(self.project, CORA, 'Desk trader', 'We want your view.')['id']
        interview_store.set_brief(self.project, self.iid, 'Ask about the hand-over.', POINTS)
        interview_store.post_question(self.project, self.iid, 'What changes?', 'q-1', CORA)
        interview_store.guest_post(self.project, self.iid, 'answer', 'The list.', 'a-1', 'il-00000000000a', 'Guest')
        interview_store.post_note(self.project, self.iid,
                                  {'Morning hand-over': {'status': 'covered', 'note': 'Done.'}}, 'k-note', CORA)
        self.summary = interview_store.post_summary(self.project, self.iid, 'You want one list.', DRAFTS,
                                                    'k-summary', CORA)

    def lines(self):
        return interview_store.load_lines(self.project, self.iid)

    def finish(self, confirm=True):
        """What the guest's confirm writes into the folder (step 3c): the items, the marker, closed."""
        interview_store.add_items(self.project, self.iid, self.summary['sequence'], PROVENANCE)
        interview_store.close(self.project, self.iid)
        if confirm:
            interview_store.confirm_binding(self.project, self.iid, 'usr_00000000000000c0',
                                            '2026-12-16T10:00:00Z')

    def refused(self, status, code, call, *args, **kwargs):
        before = self.lines()
        with self.assertRaises(Refusal) as caught:
            call(self.project, self.iid, *args, **kwargs)
        self.assertEqual((status, code), (caught.exception.status, caught.exception.code), caught.exception)
        self.assertEqual(before, self.lines(), 'a refused decision appends nothing')

    def item(self, sequence):
        return interview_store.read_item(self.project, self.iid, sequence)

    def record(self, sequence, evidence=None):
        return {'kind': 'requirement', 'id': 'task_requirement_1', 'revision': 2, 'sha256': 'b' * 64,
                'decision_id': 'task_decision_1', 'evidence': evidence or self.item(sequence)['evidence']}

    def op(self, sequence, event):
        return interview_store.item_decision_operation(self.iid, sequence, event)


class AddItemsTests(ItemsStoreCase):
    def test_the_items_then_the_marker_by_stable_id_and_a_retry_replays(self):
        made = interview_store.add_items(self.project, self.iid, 4, PROVENANCE)
        evidence = 'orchestra:interview/%s#4' % self.iid
        self.assertEqual(['%s#4:%d' % (self.iid, index) for index in range(3)],
                         [item['stable_id'] for item in made['items']])
        self.assertEqual([REQ, DEC, QUE], [item['sequence'] for item in made['items']])
        self.assertEqual({evidence}, {item['evidence'] for item in made['items']})
        self.assertEqual(['item', 'item', 'item', 'items-complete'], [line['kind'] for line in self.lines()[4:]])
        marker = self.lines()[-1]
        self.assertEqual((4, self.summary['drafts_digest']), (marker['summary_sequence'], marker['drafts_digest']))
        self.assertNotIn('author', marker)
        self.assertEqual({'service'}, {line['author']['role'] for line in self.lines()[4:7]})
        before = self.lines()
        again = interview_store.add_items(self.project, self.iid, 4, PROVENANCE)
        self.assertTrue(again['replayed'])
        self.assertEqual(before, self.lines())

    def test_a_crash_after_one_item_writes_only_the_missing_ones_on_retry(self):
        real = interview_store._append
        calls = []

        def crash(project, interview_id, line, limits):
            calls.append(line['kind'])
            if len(calls) == 2:
                raise OSError('disk gone')
            return real(project, interview_id, line, limits)

        with patch.object(interview_store, '_append', side_effect=crash):
            with self.assertRaises(OSError):
                interview_store.add_items(self.project, self.iid, 4, PROVENANCE)
        self.assertEqual(['item'], [line['kind'] for line in self.lines()[4:]])
        self.assertIsNone(interview_store.items_from_lines(self.lines()), 'no items before the marker')
        interview_store.add_items(self.project, self.iid, 4, PROVENANCE)
        stable = [line['stable_id'] for line in self.lines() if line['kind'] == 'item']
        self.assertEqual(['%s#4:%d' % (self.iid, index) for index in range(3)], stable)

    def test_only_the_newest_summary_and_only_one_marker(self):
        self.refused(409, 'summary_changed', interview_store.add_items, 3, PROVENANCE)
        self.refused(422, 'invalid', interview_store.add_items, 4, 'two\nlines')
        interview_store.add_items(self.project, self.iid, 4, PROVENANCE)
        self.assertEqual('final', self._code(lambda: self._second_marker()))

    def _second_marker(self):
        # A newer summary cannot be posted once closed; write one by the store's own writer while open.
        record = interview_store.read_interview(self.project, self.iid)
        self.assertEqual('open', record['state'])
        newer = interview_store.post_summary(self.project, self.iid, 'Two lists.', DRAFTS[:1], 'k-summary-2', CORA)
        interview_store.add_items(self.project, self.iid, newer['sequence'], PROVENANCE)

    def _code(self, call):
        with self.assertRaises(Refusal) as caught:
            call()
        return caught.exception.code


class DecisionGateTests(ItemsStoreCase):
    """C4 by state: decisions need the interview closed by its confirm, with its marker."""

    def test_no_items_and_no_decision_before_the_marker(self):
        self.assertIsNone(interview_store.items_from_lines(self.lines()))
        interview_store.close(self.project, self.iid)
        self.refused(409, 'preparing', interview_store.reject_item, REQ, self.op(REQ, 'reject'), CORA, 'No.')
        with self.assertRaises(Refusal) as caught:
            interview_store.read_item(self.project, self.iid, REQ)
        self.assertEqual('preparing', caught.exception.code)

    def test_a_marker_on_an_interview_still_open_is_not_decided_yet(self):
        interview_store.add_items(self.project, self.iid, 4, PROVENANCE)
        self.refused(409, 'preparing', interview_store.reject_item, REQ, self.op(REQ, 'reject'), CORA, 'No.')
        self.refused(409, 'preparing', interview_store.intend_accept, REQ, 'service-item-x-accept', CORA,
                     'requirement', '0' * 16)
        interview_store.close(self.project, self.iid)
        self.assertEqual('rejected', interview_store.reject_item(self.project, self.iid, REQ, self.op(REQ, 'reject'),
                                                                 CORA, 'No.')['state'])

    def test_a_not_them_interview_is_closed_with_no_marker_and_never_has_items(self):
        interview_store.close(self.project, self.iid)          # what not_them does to the folder
        self.assertIsNone(interview_store.items_from_lines(self.lines()))
        for call, args in ((interview_store.answer_item, (QUE, self.op(QUE, 'answer'), CORA, 'Me.')),
                           (interview_store.amend_item, (REQ, self.op(REQ, 'amend'), CORA, 'T', 'Text.')),
                           (interview_store.record_attempt, (REQ, 'service-x', CORA)),
                           (interview_store.cancel_intent, (REQ, 'Stop.', CORA))):
            self.refused(409, 'preparing', call, *args)
        with self.assertRaises(Refusal) as caught:
            interview_store.read_item_for_decision(self.project, self.iid, DEC)
        self.assertEqual('preparing', caught.exception.code)

    def test_the_endpoint_read_needs_the_confirmed_binding(self):
        self.finish(confirm=False)
        with self.assertRaises(Refusal) as caught:
            interview_store.read_item_for_decision(self.project, self.iid, DEC)
        self.assertEqual((409, 'binding_unconfirmed'), (caught.exception.status, caught.exception.code))
        interview_store.confirm_binding(self.project, self.iid, 'usr_00000000000000c0', '2026-12-16T10:00:00Z')
        self.assertEqual('decision', interview_store.read_item_for_decision(self.project, self.iid, DEC)['item_kind'])


class DecisionWriteTests(ItemsStoreCase):
    """C5: each decision kind is checked on WRITE by a public writer, with the room's rules."""

    def setUp(self):
        super().setUp()
        self.finish()

    def test_the_four_decisions_and_their_states(self):
        self.assertEqual('accepted', interview_store.answer_item(self.project, self.iid, QUE, self.op(QUE, 'answer'),
                                                                 CORA, 'Cora owns it.')['state'])
        amended = interview_store.amend_item(self.project, self.iid, REQ, self.op(REQ, 'amend'), CORA, 'One list',
                                             'Keep one hand-over list.', parent='job_0001')
        self.assertEqual(('amended', 'One list', 'job_0001'), (amended['state'], amended['title'], amended['parent']))
        self.assertEqual('rejected', interview_store.reject_item(self.project, self.iid, REQ, self.op(REQ, 'reject'),
                                                                 CORA, 'Not now.')['state'])
        item = self.item(DEC)
        identity = interview_store.accept_identity(self.lines(), self.iid, item)
        interview_store.intend_accept(self.project, self.iid, DEC, identity, CORA, 'decision',
                                      rooms.item_content_digest(item['title'], item['text']))
        accepted = interview_store.accept_item(self.project, self.iid, DEC, identity, CORA,
                                               dict(self.record(DEC), kind='decision'), text='Agreed.')
        self.assertEqual('accepted', accepted['state'])
        self.assertEqual(['service-'], sorted({line['operation_id'][:8] for line in self.lines()[8:]}),
                         'every decision line is in the interview\'s own namespace')

    def test_write_side_limits(self):
        self.refused(422, 'too_long', interview_store.amend_item, REQ, self.op(REQ, 'amend'), CORA, 'T', 'x' * 601)
        self.refused(422, 'reserved_text', interview_store.amend_item, REQ, self.op(REQ, 'amend'), CORA, 'T',
                     'Kind: task-checkpoint-v1\n{}')
        self.refused(422, 'invalid', interview_store.amend_item, DEC, self.op(DEC, 'amend'), CORA, 'T', 'Text.',
                     parent='job_0001')
        self.refused(422, 'invalid', interview_store.reject_item, REQ, self.op(REQ, 'reject'), CORA, 'x' * 501)
        self.refused(400, 'invalid', interview_store.answer_item, REQ, self.op(REQ, 'answer'), CORA, 'Yes.')
        self.refused(422, 'too_long', interview_store.answer_item, QUE, self.op(QUE, 'answer'), CORA, 'x' * 4001)
        self.refused(400, 'invalid', interview_store.accept_item, QUE, 'service-q', CORA, self.record(REQ))
        self.refused(422, 'invalid', interview_store.accept_item, REQ, 'service-r', CORA,
                     self.record(REQ, evidence='orchestra:room/r-000000000000#1'))
        self.refused(422, 'invalid', interview_store.accept_item, REQ, 'service-r', CORA,
                     self.record(REQ, evidence='orchestra:interview/%s#3' % self.iid))
        self.refused(422, 'invalid', interview_store.reject_item, REQ, self.op(REQ, 'reject'),
                     dict(CORA, role='guest'), 'No.')
        self.refused(404, 'not_found', interview_store.reject_item, 4, self.op(4, 'reject'), CORA, 'No.')

    def test_the_intent_cycle_and_a_cancelled_identity_is_never_used_again(self):
        item = self.item(REQ)
        first = interview_store.accept_identity(self.lines(), self.iid, item)
        intent = interview_store.intend_accept(self.project, self.iid, REQ, first, CORA, 'requirement',
                                               rooms.item_content_digest(item['title'], item['text']), 'job_0001')
        self.assertRegex(intent['nonce'], r'\A[0-9a-f]{16}\Z')
        self.assertTrue(interview_store.intend_accept(self.project, self.iid, REQ, first, CORA, 'requirement',
                                                      rooms.item_content_digest(item['title'], item['text']),
                                                      'job_0001')['replayed'])
        self.refused(409, 'accepting', interview_store.reject_item, REQ, self.op(REQ, 'reject'), CORA, 'No.')
        self.refused(409, 'accepting', interview_store.amend_item, REQ, self.op(REQ, 'amend'), CORA, 'T', 'Text.')
        other = dict(CORA, id='usr_00000000000000c1', name='Cody Ward')
        self.assertEqual([CORA], interview_store.record_attempt(self.project, self.iid, REQ, first, other))
        cancel = interview_store.cancel_intent(self.project, self.iid, REQ, 'Wrong job.', CORA,
                                               ['task_requirement_1', 'task_requirement_1'], False)
        self.assertEqual((['task_requirement_1'], False), (cancel['records'], cancel['record_may_exist']))
        self.refused(409, 'cancelled', interview_store.intend_accept, REQ, first, CORA, 'requirement',
                     rooms.item_content_digest(item['title'], item['text']))
        self.refused(409, 'cancelled', interview_store.accept_item, REQ, first, CORA, self.record(REQ))
        self.refused(409, 'not_accepting', interview_store.cancel_intent, REQ, 'Again.', CORA)
        second = interview_store.accept_identity(self.lines(), self.iid, self.item(REQ))
        self.assertTrue(second.endswith('-c1-accept'), second)

    def test_at_most_five_people_try_one_intent(self):
        item = self.item(REQ)
        identity = interview_store.accept_identity(self.lines(), self.iid, item)
        interview_store.intend_accept(self.project, self.iid, REQ, identity, CORA, 'requirement',
                                      rooms.item_content_digest(item['title'], item['text']))
        for number in range(1, rooms.MAX_ATTEMPT_AUTHORS):
            interview_store.record_attempt(self.project, self.iid, REQ, identity,
                                           dict(CORA, id='usr_0000000000000%03d' % number))
        self.refused(409, 'accepting', interview_store.record_attempt, REQ, identity,
                     dict(CORA, id='usr_00000000000009ff'))


class StoredItemLineTests(ItemsStoreCase):
    """The guarded parse takes the new kinds: a damaged one is 500 ``damaged``, a torn tail set aside."""

    def setUp(self):
        super().setUp()
        self.finish()
        self.segment = next(self.project.joinpath('.interviews', self.iid).glob('*.jsonl'))
        self.good = self.segment.read_bytes()

    def damaged(self, line):
        self.segment.write_bytes(self.good + json.dumps(line).encode() + b'\n')
        try:
            with self.assertRaises(Refusal) as caught:
                self.lines()
            self.assertEqual((500, 'damaged'), (caught.exception.status, caught.exception.code), line)
        finally:
            self.segment.write_bytes(self.good)

    def test_damaged_item_and_decision_lines(self):
        base = {'schema_version': 1, 'sequence': 9, 'operation_id': 'service-bad', 'created_at': '2026-12-16T10:00:00Z'}
        item = dict(self.lines()[REQ - 1], sequence=9, operation_id='service-bad')
        self.damaged(dict(item, evidence='orchestra:interview/%s#3' % self.iid))       # not its summary
        self.damaged(dict(item, stable_id='%s#4:x' % self.iid))
        self.damaged(dict(item, author=CORA))                                          # an item is the service's
        self.damaged(dict(base, kind='items-complete', summary_sequence=4, drafts_digest='x'))
        event = dict(base, kind='item-event', target_sequence=REQ, event='accept', state='accepted', author=CORA,
                     text='', record=self.record(REQ, evidence='orchestra:room/r-000000000000#1'))
        self.damaged(event)
        self.damaged(dict(event, event='reject', state='rejected', record=self.record(REQ)))
        intent = dict(base, kind='item-intent', target_sequence=REQ, action='accept', identity='service-i',
                      record_kind='requirement', content='0' * 16, author=CORA)
        self.damaged(intent)                                                           # no nonce
        self.damaged(dict(intent, nonce='0' * 16, author=dict(CORA, role='service')))
        cancel = dict(base, kind='item-intent-cancel', target_sequence=REQ, identity='service-i', reason='r',
                      records=['x'] * 11, record_may_exist=False, author=CORA)
        self.damaged(cancel)

    def test_a_torn_item_line_at_a_segments_tail_is_set_aside(self):
        self.segment.write_bytes(self.good + b'{"kind":"item-event","target_sequence":')
        self.assertEqual(len(self.good.splitlines()), len(self.lines()))
        self.assertEqual(self.good, self.segment.read_bytes())

    def test_the_guest_never_sees_an_item_line(self):
        shown = interview_links.guest_messages(self.lines(), 'il-00000000000a')
        self.assertEqual(['question', 'answer', 'summary'], [line['kind'] for line in shown])


class SourceLineTests(unittest.TestCase):
    def test_the_fixed_source_line_and_briefing_knows_it(self):
        evidence = rooms.interview_evidence('iv-0123456789ab', 4)
        line = rooms.guest_interview_source_line(evidence)
        self.assertEqual('Source: guest interview (orchestra:interview/iv-0123456789ab#4)', line)
        self.assertEqual(evidence, rooms.parse_guest_interview_source(line + '\n\nText.'))
        self.assertEqual('guest interview', briefing.guest_interview_source(line + '\nText.'))
        self.assertIsNone(briefing.guest_interview_source('Text.\n' + line))
        for bad in ('orchestra:room/r-000000000000#1', 'orchestra:interview/iv-0123456789ab#0'):
            with self.assertRaises(Refusal):
                rooms.guest_interview_source_line(bad)


class EndpointShapeTests(unittest.TestCase):
    """S2's pointer and older-kit validator tests, on the seams."""

    def test_requirement_http_checked_body_accepts_the_interview_pointer(self):
        import requirement_http
        body = {'expected_revision': 1, 'expected_sha256': 'a' * 64,
                'pointer': 'orchestra:interview/iv-0123456789ab#7'}
        self.assertEqual(body['pointer'], requirement_http.checked_body(body, 'accept')['pointer'])
        self.assertEqual('orchestra:room/r-0123456789ab#7', requirement_http.checked_body(
            dict(body, pointer='orchestra:room/r-0123456789ab#7'), 'accept')['pointer'])
        for bad in ('orchestra:interview/bad#7', 'orchestra:interview/iv-0123456789ab#0'):
            with self.assertRaises(ValueError):
                requirement_http.checked_body(dict(body, pointer=bad), 'accept')

    def test_the_room_pointer_check_is_unchanged(self):
        self.assertEqual('orchestra:room/r-0123456789ab#12', rooms.check_evidence('orchestra:room/r-0123456789ab#12'))
        with self.assertRaises(Refusal):
            rooms.check_evidence('orchestra:interview/iv-0123456789ab#4')
        self.assertEqual('orchestra:interview/iv-0123456789ab#4',
                         rooms.check_evidence('orchestra:interview/iv-0123456789ab#4', rooms.INTERVIEW_EVIDENCE))

    def test_older_kit_validators_take_the_requirement_and_proposal_shapes(self):
        import proposal_records
        import requirement_records
        evidence = rooms.interview_evidence('iv-0123456789ab', 4)
        source = rooms.guest_interview_source_line(evidence)
        requirement_records.validate_payload({
            'schema_version': 1, 'operation_id': 'op-iv-compat-1', 'operation': 'draft', 'kind': 'requirement',
            'key': 'REQ-IV1', 'title': DRAFTS[0]['title'],
            'description': source + '\n\n' + DRAFTS[0]['text'] + '\n\n' + evidence,
            'acceptance_state': 'draft', 'parent': 'epic-1'})
        proposal_records.validate_payload({
            'schema_version': 1, 'operation': 'submit', 'submitter': 'account:usr_00000000000000c0',
            'target': {'kind': 'requirement-new'}, 'text': source + '\n\n' + DRAFTS[0]['text'],
            'rationale': DRAFTS[0]['title'], 'evidence': [evidence], 'operation_id': 'op-prop-1'})


class InterviewItemsBackend(ItemsBackend):
    """The rooms test's canonical-record stub, keeping the interview harness's folder and switch."""


class ItemsHttp(Posting):
    """Helpers: an interview finished as the guest's confirm leaves it (step 3c), over HTTP."""

    def setUp(self):
        super().setUp()
        files_root, enabled = self.backend.files_root, self.backend.interview_links_enabled
        self.backend.__class__ = InterviewItemsBackend
        ItemsBackend.__init__(self.backend, self.service)
        self.backend.files_root, self.backend.interview_links_enabled = files_root, enabled
        self.backend.jobs = [{'id': 'job_0001', 'title': 'The project job'}]

    def path(self, made, tail=''):
        return '/v1/projects/north/interviews/%s%s' % (made['interview']['id'], tail)

    def summarised(self):
        made, answer, cookie = self.answered()
        status, body = self.call('POST', self.posts(made),
                                 {'kind': 'note', 'points': {'Morning hand-over': {'status': 'covered', 'note': ''}}},
                                 self.cora, key='web-note-1')
        self.assertEqual(201, status, body)
        status, body = self.call('POST', self.posts(made), {'kind': 'summary', 'text': 'You want one list.',
                                                            'drafts': DRAFTS}, self.cora, key='web-summary-1')
        self.assertEqual(201, status, body)
        return made, body['line']

    def finished(self, confirm=True, items=True):
        made, summary = self.summarised()
        folder, iid = self.files_root / 'north', made['interview']['id']
        if confirm:
            self.act('confirm-binding', made, key='web-confirm-binding')
        else:          # the link bound with its check code, which confirms it: take that back (G12)
            with self.store.lock:
                interview_store.clear_binding_confirmation(folder, iid)
                record = self.record(made)
                record.update(binding_confirmed_by=None, binding_confirmed_at=None, binding_confirmed_how=None)
                self.store.save()
        with self.store.lock:
            record = self.record(made)
            record.update(state='finished', finished_at=now_iso(self.clock()),
                          confirmed_summary_sequence=summary['sequence'],
                          confirmed_drafts_digest=summary['drafts_digest'], bound_session_hash=None,
                          bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None)
            interview_links.check_record(record)
            self.store.save()
            self.summary_sequence = summary['sequence']
            self.req, self.dec, self.que = (summary['sequence'] + offset for offset in (1, 2, 3))
            if items:
                interview_store.add_items(folder, iid, summary['sequence'], PROVENANCE)
                interview_store.close(folder, iid)
                record['items_complete_at'] = now_iso(self.clock())
                interview_links.check_record(record)
                self.store.save()
        return made

    def decide(self, made, sequence, event, body, token=None, key=None):
        return self.call('POST', self.path(made, '/items/%d/%s' % (sequence, event)), body,
                         token if token is not None else self.cora,
                         key=key or 'web-%s-%d' % (event.replace('/', '-'), sequence))


class ItemsReadTests(ItemsHttp, GuestCase):
    def test_the_read_gains_progress_warning_trust_and_the_items_part(self):
        made, _summary = self.summarised()
        status, read = self.call('GET', self.path(made), token=self.cora)
        self.assertEqual(200, status, read)
        self.assertEqual('1 of 2 covered', read['progress'])
        self.assertEqual(interview_links.BRIEF_EDITOR_WARNING, read['brief_warning'])
        self.assertEqual({'answer': 'unreviewed', 'note': 'unreviewed', 'summary': 'unreviewed'},
                         {line['kind']: line['trust'] for line in read['lines'] if 'trust' in line})
        self.assertEqual((None, False, None), (read['items'], read['preparing'], read['notice']))

    def test_preparing_after_the_confirm_until_the_marker_then_the_items(self):
        made = self.finished(items=False)
        # Step 3c completes the items on a member read (C6); here the read is held back from it, to
        # show the state between the confirm's save and the marker.
        with patch.object(interview_links, 'complete_items', return_value=None):
            _status, read = self.call('GET', self.path(made), token=self.cora)
        self.assertEqual((True, interview_store.PREPARING_MESSAGE, None),
                         (read['preparing'], read['preparing_message'], read['items']))
        status, answer = self.call('GET', self.path(made, '/items/%d' % self.req), token=self.cora)
        self.assertEqual((404, 'not_found'), (status, answer['error']['code']))
        with self.store.lock:
            folder = self.files_root / 'north'
            interview_store.add_items(folder, made['interview']['id'], self.summary_sequence, PROVENANCE)
        status, items = self.call('GET', self.path(made, '/items'), token=self.cora)
        self.assertEqual(200, status, items)
        self.assertEqual(['requirement', 'decision', 'question'], [item['item_kind'] for item in items['items']])
        self.assertEqual((False, interview_store.ACCEPT_NOTICE, self.summary_sequence),
                         (items['preparing'], items['notice'], items['confirmed_summary']['sequence']))

    def test_one_reader_gate_for_the_read_its_items_and_its_export(self):
        made = self.finished()
        for tail in ('', '/items', '/items/%d' % self.req, '/export?format=markdown', '/export?format=jsonl'):
            for who in (self.vera, self.carl):
                status, answer = self.call('GET', self.path(made, tail), token=who)
                self.assertEqual(403, status, (tail, answer))
            self.assertEqual(200, self.call('GET', self.path(made, tail), token=self.cora)[0], tail)
        status, exported = self.call('GET', self.path(made, '/export?format=markdown'), token=self.olive)
        self.assertIn('## Items', exported['text'])
        self.assertIn(PROVENANCE, exported['text'])

    def test_no_read_serves_an_intents_nonce(self):
        made = self.finished()
        self.backend.fail_native = 'requirements.create'
        status, _answer = self.decide(made, self.req, 'accept', {})
        self.assertEqual(503, status)
        stored = [line for line in self.lines(made) if line['kind'] == 'item-intent']
        self.assertEqual(1, len(stored))
        nonce = stored[0]['nonce']
        for tail in ('', '/export?format=jsonl', '/export?format=markdown', '/items', '/items/%d' % self.req):
            status, answer = self.call('GET', self.path(made, tail), token=self.cora)
            self.assertEqual(200, status, tail)
            self.assertNotIn(nonce, json.dumps(answer), tail)


class DecisionRouteTests(ItemsHttp, GuestCase):
    def test_accept_a_requirement_with_the_source_line(self):
        made = self.finished()
        status, answer = self.decide(made, self.req, 'accept', {'note': 'Agreed.'})
        self.assertEqual(200, status, answer)
        self.assertEqual('accepted', answer['state'])
        evidence = 'orchestra:interview/%s#%d' % (made['interview']['id'], self.summary_sequence)
        [created] = self.backend.requirements.values()
        self.assertEqual('Source: guest interview (%s)\n\nKeep one list for the hand-over.\n\n%s' % (evidence, evidence),
                         created['description'])
        self.assertEqual(('job_0001', evidence), (created['parent'], created['decision_pointer']))
        item = self.call('GET', self.path(made, '/items/%d' % self.req), token=self.cora)[1]
        self.assertEqual((created['id'], evidence), (item['record']['id'], item['record']['evidence']))
        self.assertEqual(200, self.decide(made, self.req, 'accept', {'note': 'Agreed.'})[0], 'the same key replays')

    def test_accept_a_decision_through_the_endpoints_interview_branch(self):
        made = self.finished()
        sent = []
        real = self.backend.room_decision

        def capture(principal, project_id, fields, key=None):
            sent.append(dict(fields))
            return real(principal, project_id, fields, key)

        self.backend.room_decision = capture
        status, answer = self.decide(made, self.dec, 'accept', {})
        self.assertEqual(200, status, answer)
        [fields] = sent
        self.assertEqual({'operation', 'source', 'interview_id', 'sequence', 'title', 'text', 'evidence',
                          'operation_id'}, set(fields))
        self.assertEqual(('interview', made['interview']['id'], self.dec), (fields['source'], fields['interview_id'],
                                                                      fields['sequence']))

    def test_reject_amend_and_answer(self):
        made = self.finished()
        status, amended = self.decide(made, self.req, 'amend', {'title': 'One list', 'text': 'Keep one list.'})
        self.assertEqual((200, 'amended'), (status, amended['state']), amended)
        status, rejected = self.decide(made, self.req, 'reject', {'reason': 'Not now.'})
        self.assertEqual((200, 'rejected'), (status, rejected['state']), rejected)
        self.assertEqual(200, self.decide(made, self.req, 'reject', {'reason': 'Not now.'})[0], 'the same key replays')
        status, again = self.decide(made, self.req, 'reject', {'reason': 'Not now.'}, key='web-reject-other')
        self.assertEqual((409, 'final'), (status, again['error']['code']))
        status, answered = self.decide(made, self.que, 'answer', {'text': 'Cora owns it.'})
        self.assertEqual((200, 'accepted'), (status, answered['state']), answered)

    def test_accept_and_answer_need_the_confirmed_binding_reject_does_not(self):
        made = self.finished(confirm=False)
        for sequence, event, body in ((self.req, 'accept', {}), (self.que, 'answer', {'text': 'Me.'})):
            status, answer = self.decide(made, sequence, event, body)
            self.assertEqual((409, 'binding_unconfirmed'), (status, answer['error']['code']), event)
        self.assertEqual(200, self.decide(made, self.req, 'reject', {'reason': 'No.'})[0])

    def test_the_posts_authority_decides_items(self):
        made = self.finished()
        before = self.lines(made)
        for who in (self.vera, self.carl, self.nora):
            for sequence, event, body in ((self.req, 'accept', {}), (self.req, 'reject', {'reason': 'No.'}),
                                          (self.que, 'answer', {'text': 'Me.'}),
                                          (self.req, 'intent/cancel', {'reason': 'No.'})):
                status, answer = self.decide(made, sequence, event, body, token=who,
                                             key='web-denied-%s-%d' % (event.replace('/', '-'), sequence))
                self.assertIn(status, (403, 404), (event, answer))
        self.backend.interview_links_enabled = False
        status, _answer = self.decide(made, self.req, 'reject', {'reason': 'No.'}, key='web-off')
        self.assertNotEqual(200, status)
        self.assertEqual(before, self.lines(made))
        status, answer = self.decide(made, self.req, 'reject', {'reason': 'No.'}, key='service-reject-x')
        self.assertEqual(422, status, answer)

    def test_a_demoted_inviter_still_reads_but_decides_nothing(self):
        made = self.finished()
        self.demote('cora')
        self.assertEqual(200, self.call('GET', self.path(made, '/items'), token=self.cora)[0])
        before = self.lines(made)
        for sequence, event, body in ((self.req, 'reject', {'reason': 'No.'}), (self.que, 'answer', {'text': 'Me.'}),
                                      (self.req, 'amend', {'title': 'T', 'text': 'Text.'})):
            status, answer = self.decide(made, sequence, event, body)
            self.assertEqual(403, status, (event, answer))
        self.assertEqual(before, self.lines(made))

    def test_a_cancelled_intent_and_a_fresh_acceptance(self):
        made = self.finished()
        self.backend.fail_native = 'requirements.create'
        self.assertEqual(503, self.decide(made, self.req, 'accept', {})[0])
        status, answer = self.decide(made, self.req, 'reject', {'reason': 'No.'})
        self.assertEqual((409, 'accepting'), (status, answer['error']['code']))
        status, cancel = self.decide(made, self.req, 'intent/cancel', {'reason': 'Start over.'})
        self.assertEqual(200, status, cancel)
        # The failed attempt left no journal row: its outcome is unknown, so a record may exist.
        self.assertEqual(([], True), (cancel['records'], cancel['record_may_exist']))
        status, answer = self.decide(made, self.req, 'accept', {}, key='web-accept-again')
        self.assertEqual((200, 'accepted'), (status, answer['state']), answer)


class FinishedLinkRaceTests(ItemsHttp, GuestCase):
    """C4: a revoke, a "Not them" or a re-issue that lands during a decision. The accept's runs inside
    its tracker write (after the intent, before the accepted event); the others' as the route takes
    the interview's lock (after its first check, before its write). S1 refuses each on a finished
    link (409) and the decision completes: nothing in the race can end a finished link."""

    ACTIONS = (('revoke', {}), ('not-them', {}), ('reissue', {'link_id': None}))

    def race(self, made):
        answers = []
        for action, extra in self.ACTIONS:
            status, answer = self.call('POST', self.path(made, '/' + action),
                                       {'link_id': made['link']['id']}, self.cora,
                                       key='web-race-%s' % action)
            answers.append((action, status, answer))
        return answers

    def assertAllRefused(self, made, answers):
        self.assertEqual([(action, 409) for action, _ in self.ACTIONS], [(a, s) for a, s, _ in answers], answers)
        self.assertEqual('finished', self.record(made)['state'])

    def test_inside_the_tracker_write_of_an_accept(self):
        for kind, hook in (('requirement', 'owner_requirements'), ('decision', 'room_decision')):
            with self.subTest(kind=kind):
                made = self.finished()
                sequence = self.req if kind == 'requirement' else self.dec
                answers = []
                real = getattr(self.backend, hook)

                def hooked(*args, **kwargs):
                    if not answers:
                        answers.extend(self.race(made))
                    return real(*args, **kwargs)

                setattr(self.backend, hook, hooked)
                try:
                    status, answer = self.decide(made, sequence, 'accept', {})
                finally:
                    setattr(self.backend, hook, real)
                self.assertAllRefused(made, answers)
                self.assertEqual((200, 'accepted'), (status, answer['state']), answer)

    def test_between_the_check_and_the_write_of_reject_amend_and_answer(self):
        for which, event, body in (('req', 'reject', {'reason': 'No.'}),
                                   ('req', 'amend', {'title': 'One list', 'text': 'Keep one list.'}),
                                   ('que', 'answer', {'text': 'Cora owns it.'})):
            with self.subTest(event=event):
                made = self.finished()
                sequence = getattr(self, which)
                answers = []
                real = interview_links.interview_lock

                def hooked(folder, interview_id):
                    if not answers:
                        answers.extend(self.race(made))
                    return real(folder, interview_id)

                with patch.object(interview_links, 'interview_lock', side_effect=hooked):
                    status, answer = self.decide(made, sequence, event, body)
                self.assertAllRefused(made, answers)
                self.assertEqual(200, status, answer)


if __name__ == '__main__':
    unittest.main()
