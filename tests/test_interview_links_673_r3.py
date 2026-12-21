"""kittrial-5bb.673 S2 stack r3: REQUEST CHANGES 01a2993a (Codex's review of r2, R2-01 to R2-06).

r01 (MUST): a re-issue on an interview with a finished link answers FINISHED_LINK, also after a normal
confirm has closed the folder; CLOSED ("its link was used by someone else") is kept for "Not them".

r03 (MUST): a direct item lookup before the completion marker answers 404 (design 2.5 step 6, I12),
also after a "Not them" closure; the decisions keep 409 ``preparing``.

r04 (MUST, security): the session a summary belongs to is recorded when it is written: a member's ack
and summary carry ``session_link``, the interview's live link at that moment. A guest's ``me.summary``,
confirm and correct take only a summary of their own link, written before or after their first answer;
a line without ``session_link`` belongs to no guest's session.

r05 (MUST, security): the same rule for the guest's messages and the transcript: no earlier session's
ack or summary is shown or handed over (design G14).

r06 (SHOULD): no partial batch shows before the marker: the member read's lines and the exports carry
no item line until the marker is written.
"""
import json
import unittest
from unittest.mock import patch

import interview_links
import interview_store
# The modules, not their test classes: a class imported here would run again in this module.
import test_interview_links_673_r2 as r2
from test_interview_links_673_s3a import CORA, DRAFT
from test_interview_links_guest import GuestCase

SECOND = r2.SECOND


class Helpers(r2.Helpers):
    def guest_texts(self, me):
        return [line.get('text') for line in me['messages']]

    def own_session(self, made, two, answer, morsel, key):
        """A question in ``two``'s session, its guest's answer and a summary of it: the summary's sequence."""
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'And now?'},
                                        self.cora, key='web-question-' + key)[0])
        self.assertEqual(200, self.write(two, morsel.value, 'answer', {'text': 'Now this.', 'operation_id': 'g-' + key},
                                         csrf=answer['csrf'])[0])
        return self.summary(made, key='web-summary-' + key, text='Second view.')

    def confirm_on(self, link, answer, morsel, sequence, operation_id):
        return self.write(link, morsel.value, 'confirm', {'summary_sequence': sequence, 'operation_id': operation_id},
                          csrf=answer['csrf'])

    def correct_on(self, link, answer, morsel, operation_id):
        return self.write(link, morsel.value, 'correct', {'text': 'Not quite.', 'operation_id': operation_id},
                          csrf=answer['csrf'])


class ReissueAnswerTests(Helpers, GuestCase):
    """r01: which refusal a re-issue gets on a closed interview."""

    def assertReissueRefused(self, made, message):
        before = self.everything(made)
        for link_id in (None, made['link']['id']):
            with self.subTest(link_id=link_id):
                answer = self.reissue(made, link_id, 409)
                self.assertEqual(('conflict', message), (answer['error']['code'], answer['error']['message']))
        self.assertEqual(before, self.everything(made))

    def test_after_a_normal_confirm_the_answer_is_finished_link(self):
        made, answer, cookie, sequence = self.summarised()
        self.assertEqual(200, self.confirm(made, answer, cookie, sequence)[0])
        self.assertEqual('closed', self.folder_record(made)['state'])
        self.assertReissueRefused(made, interview_links.FINISHED_LINK)

    def test_after_not_them_the_answer_is_closed(self):
        made, _answer, _cookie = self.answered()
        self.act('not-them', made)
        self.assertEqual('closed', self.folder_record(made)['state'])
        self.assertReissueRefused(made, interview_links.CLOSED % self.folder_record(made)['label'])


class ItemLookupTests(Helpers, GuestCase):
    """r03: GET .../items/{seq} before the marker is 404; a decision is still 409 preparing."""

    def item(self, made, sequence):
        return self.call('GET', '/v1/projects/north/interviews/%s/items/%d' % (made['interview']['id'], sequence),
                         None, self.cora)

    def test_before_the_marker_an_item_lookup_is_404(self):
        made, sequence = self.stalled()
        for number in (sequence + 1, sequence + 2, 999):
            with self.subTest(sequence=number):
                status, answer = self.item(made, number)
                self.assertEqual((404, 'not_found'), (status, answer['error']['code']), answer)

    def test_after_not_them_an_item_lookup_is_404(self):
        made, _answer, _cookie, sequence = self.summarised()
        self.act('not-them', made)
        status, answer = self.item(made, sequence + 1)
        self.assertEqual((404, 'not_found'), (status, answer['error']['code']), answer)

    def test_a_decision_before_the_marker_is_still_409_preparing(self):
        made, sequence = self.stalled()
        with patch.object(interview_links, 'complete_items', return_value=None):
            status, answer = self.call('POST', '/v1/projects/north/interviews/%s/items/%d/reject'
                                       % (made['interview']['id'], sequence + 1), {'reason': 'No.'}, self.cora,
                                       key='web-reject-early')
        self.assertEqual((409, 'preparing'), (status, answer['error']['code']), answer)


class SummarySessionTests(Helpers, GuestCase):
    """r04: every ordering of a summary and a replacement link. ``me.summary``, confirm and correct agree."""

    def assertNotThis(self, link, answer, morsel, sequence):
        status, me, _ = self.me(link, morsel.value)
        self.assertEqual(200, status, me)
        self.assertIsNone(me['summary'], me)
        self.assertRefused(self.confirm_on(link, answer, morsel, sequence, 'g-confirm-not'), 409, 'no_summary')
        self.assertRefused(self.correct_on(link, answer, morsel, 'g-correct-not'), 409, 'no_summary')

    def assertThis(self, link, answer, morsel, sequence):
        status, me, _ = self.me(link, morsel.value)
        self.assertEqual(200, status, me)
        self.assertEqual(sequence, (me['summary'] or {}).get('sequence'), me)
        status, body, _ = self.confirm_on(link, answer, morsel, sequence, 'g-confirm-this')
        self.assertEqual((200, sequence), (status, body.get('summary_sequence')), body)

    def test_a_summary_written_after_a_named_reissue_before_the_new_guests_first_answer_is_theirs(self):
        made, _answer, _cookie, _first = self.summarised()
        two = self.act('reissue', made, expect=201)[1]
        answer, morsel, _ = self.start(two)
        sequence = self.summary(made, key='web-summary-before-answer', text='Your view, before you answer.')
        self.assertThis(two, answer, morsel, sequence)

    def test_a_summary_written_after_a_reissue_without_link_id_before_any_answer_is_theirs(self):
        made, _answer, _cookie, _first = self.summarised()
        self.act('revoke', made)
        two = self.reissue(made, None, 201)
        answer, morsel, _ = self.start(two)
        sequence = self.summary(made, key='web-summary-before-answer', text='Your view, before you answer.')
        self.assertThis(two, answer, morsel, sequence)

    def test_an_earlier_links_summary_with_no_guest_line_and_a_null_predecessor_is_not_theirs(self):
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        sequence = self.summary(made, key='web-summary-unanswered', text='Written while the first link waited.')
        self.act('revoke', made)
        two = self.reissue(made, None, 201)
        self.assertIsNone(two['link']['reissued_from'])
        answer, morsel, _ = self.start(two)
        self.assertNotThis(two, answer, morsel, sequence)

    def test_an_earlier_sessions_summary_after_a_named_reissue_is_not_theirs(self):
        made, _answer, _cookie, sequence = self.summarised()
        two = self.act('reissue', made, expect=201)[1]
        answer, morsel, _ = self.start(two)
        self.assertNotThis(two, answer, morsel, sequence)

    def test_an_earlier_sessions_summary_after_a_revoke_and_a_reissue_without_link_id_is_not_theirs(self):
        made, _answer, _cookie, sequence = self.summarised()
        self.act('revoke', made)
        two = self.reissue(made, None, 201)
        answer, morsel, _ = self.start(two)
        self.assertNotThis(two, answer, morsel, sequence)

    def test_the_first_links_summary_written_before_its_guest_answers_is_theirs(self):
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        answer, morsel, _ = self.start(made)
        sequence = self.summary(made, key='web-summary-early', text='Before you say anything.')
        self.assertThis(made, answer, morsel, sequence)

    def test_a_summary_line_with_no_session_link_belongs_to_no_guest(self):
        """The rule for a folder written before r3 (no summary line names its session): such a summary
        is never shown to a guest, confirmed or corrected; the member writes a new one."""
        made, answer, cookie = self.answered()
        line = interview_store.post_summary(self.folder(), made['interview']['id'], 'Written before r3.', [DRAFT],
                                            'legacy-summary', CORA)
        self.assertNotIn('session_link', line)
        self.assertNotThis(made, answer, cookie, line['sequence'])


class GuestMessagesBoundaryTests(Helpers, GuestCase):
    """r05: an earlier session's ack and summary are in neither the guest's messages nor the transcript."""

    EARLIER = ('Thanks, one list it is.', 'You want one list.')

    def earlier_session(self):
        made, answer, cookie = self.answered()
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'ack', 'text': self.EARLIER[0]},
                                        self.cora, key='web-ack-1')[0])
        self.summary(made, key='web-summary-1', text=self.EARLIER[1])
        return made

    def check(self, made, two):
        answer, morsel, _ = self.start(two)
        status, me, _ = self.me(two, morsel.value)
        self.assertEqual(200, status, me)
        for text in self.EARLIER:
            self.assertNotIn(text, json.dumps(me), me)
        sequence = self.own_session(made, two, answer, morsel, 'two')
        status, me, _ = self.me(two, morsel.value)
        self.assertIn('Second view.', self.guest_texts(me))
        for text in self.EARLIER:
            self.assertNotIn(text, json.dumps(me), me)
        status, body, _ = self.confirm_on(two, answer, morsel, sequence, 'g-confirm-two')
        self.assertEqual(200, status, body)
        self.assertIn('Summary: Second view.', body['transcript'])
        for text in self.EARLIER:
            self.assertNotIn(text, body['transcript'])

    def test_after_a_named_reissue(self):
        made = self.earlier_session()
        self.check(made, self.act('reissue', made, expect=201)[1])

    def test_after_a_revoke_and_a_reissue_without_link_id(self):
        made = self.earlier_session()
        self.act('revoke', made)
        self.check(made, self.reissue(made, None, 201))

    def test_the_first_session_still_sees_its_own_ack_and_summary(self):
        made = self.earlier_session()
        status, me, _ = self.me(made, self.start_cookie)
        self.assertEqual(200, status, me)
        self.assertEqual(list(self.EARLIER), [text for text in self.guest_texts(me) if text in self.EARLIER])

    def answered(self):
        made, answer, cookie = super().answered()
        self.start_cookie = cookie.value
        return made, answer, cookie


class PartialBatchTests(Helpers, GuestCase):
    """r06: an item write that stopped between two appends shows no item anywhere before the marker."""

    def partial(self):
        made, answer, cookie, sequence = self.summarised(drafts=(DRAFT, SECOND))
        real = interview_store._append
        seen = []

        def append(project, interview_id, line, limits):
            if line['kind'] == 'item':
                seen.append(line['sequence'])
                if len(seen) == 2:
                    raise OSError(5, 'synthetic failure between two item appends')
            return real(project, interview_id, line, limits)

        with patch.object(interview_store, '_append', side_effect=append):
            status, body, _ = self.confirm(made, answer, cookie, sequence)
        self.assertEqual((200, 'finished'), (status, body['state']), body)
        self.assertEqual(['question', 'answer', 'summary', 'item'], self.kinds(made))
        return made

    def export(self, made, wanted):
        status, body = self.call('GET', '/v1/projects/north/interviews/%s/export?format=%s'
                                 % (made['interview']['id'], wanted), None, self.cora)
        self.assertEqual(200, status, body)
        return body['text']

    def test_no_item_line_in_the_read_or_the_exports_before_the_marker(self):
        made = self.partial()
        with patch.object(interview_links, 'complete_items', return_value=None):
            status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual(['question', 'answer', 'summary'], [line['kind'] for line in read['lines']])
        self.assertTrue(read['preparing'])
        jsonl = [json.loads(row) for row in self.export(made, 'jsonl').splitlines() if row.strip()]
        self.assertEqual(['question', 'answer', 'summary'], [line['kind'] for line in jsonl])
        markdown = self.export(made, 'markdown')
        self.assertNotIn('## Items', markdown)
        self.assertNotIn('Keep one list for the hand-over.', markdown.split('## Transcript', 1)[1])

    def test_once_the_marker_is_written_the_items_show(self):
        made = self.partial()
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'],
                         [line['kind'] for line in read['lines']])
        jsonl = [json.loads(row) for row in self.export(made, 'jsonl').splitlines() if row.strip()]
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'],
                         [line['kind'] for line in jsonl])



class CorrectRefusalOrderTests(Helpers, GuestCase):
    """agy addendum a1 (N1), pins: the correct's ``no_summary`` refusal comes before the guest's write
    limit and pacing slot. These writes do NOT advance the clock (``GuestCase.write``, not the
    ``Confirming`` helper that steps past ``GUEST_WRITE_INTERVAL``), so a refused correct that spent the
    slot would make the next write a 429."""

    def raw(self, link, morsel, answer, action, body):
        return GuestCase.write(self, link, morsel.value, action, body, csrf=answer['csrf'])

    def replacement(self):
        made, _answer, _cookie, _sequence = self.summarised()
        two = self.act('reissue', made, expect=201)[1]
        answer, morsel, _ = self.start(two)
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'Anything else?'},
                                        self.cora, key='web-question-pin')[0])
        return made, two, answer, morsel

    def test_a_refused_correct_spends_no_pacing_slot(self):
        _made, two, answer, morsel = self.replacement()
        self.assertRefused(self.raw(two, morsel, answer, 'correct', {'text': 'Not quite.', 'operation_id': 'g-fix-1'}),
                           409, 'no_summary')
        status, body, _ = self.raw(two, morsel, answer, 'answer', {'text': 'Nothing.', 'operation_id': 'g-a-pin'})
        self.assertEqual(200, status, body)

    def test_with_the_write_limit_reached_a_correct_is_still_no_summary(self):
        _made, two, answer, morsel = self.replacement()
        with patch.object(interview_links, 'GUEST_WRITE_LIMIT', 1):
            self.assertRefused(self.raw(two, morsel, answer, 'correct', {'text': 'Not quite.',
                                                                           'operation_id': 'g-fix-2'}),
                               409, 'no_summary')
            status, body, _ = self.raw(two, morsel, answer, 'answer', {'text': 'Nothing.', 'operation_id': 'g-a-cap'})
            self.assertEqual((409, 'conflict'), (status, body['error']['code']), body)


class InviterFaultPageTests(unittest.TestCase):
    """agy addendum a2 (N4.1): an inviter whose notices carry the recovery fault sees no 'being
    prepared' line under it (tests/web_interview_guest.mjs, a new scenario)."""

    run_page = r2.MemberPageTests.run_page

    def test_the_inviter_sees_the_fault_once_and_no_preparing_line(self):
        self.run_page('member-inviter-fault')


if __name__ == '__main__':
    unittest.main()
