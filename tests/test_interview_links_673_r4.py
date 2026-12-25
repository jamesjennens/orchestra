"""kittrial-5bb.673 S2 stack r4: REQUEST CHANGES 01a29c34 (the coordinator, from agy's review of r3).

n1 (MUST, security): a member's ack or summary is written in the session of the link that was live at
the ONE moment the post was checked. ``check_post_target`` decides the live link once, under
``store.lock`` in the same section as the append, and the route writes that id. Before r4 the route
read the clock a second time at the write (``live_link``). A link that expired between the two reads
gave ``session_link=None``: the line named no session, and the guest of the next link was shown it
(``guest_messages``), the cross-session leak that r04/r05 closed. A link that is not live at the check
is refused with 409 ``NO_LIVE_LINK`` and nothing is written. The route never writes an ack or summary
without ``session_link``.

n3 (SHOULD): while a partial batch is hidden (``batch_lines``), the member read's ``last_sequence`` is
the last line it shows, so the page offers no "More messages" for lines it will never show.
"""
import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import http_service
import interview_links
# The modules, not their test classes: a class imported here would run again in this module.
import test_interview_links_673_r3 as r3
from test_interview_links_673_s3a import DRAFT
from test_interview_links_guest import GuestCase

class Helpers(r3.Helpers):
    partial = r3.PartialBatchTests.partial

    def expire_links(self, made):
        """End the life of the interview's pending links now, on the monotone clock, and nothing else:
        moving the clock that far would also end the member's session (30 minutes idle)."""
        with self.service.store.lock:
            for record in self.service.state['interview_links'].values():
                if record['interview_id'] == made['interview']['id'] and record['state'] == 'pending':
                    record['expires_at'] = self.service._expiry_now()
                    interview_links.check_record(record)
            self.service.store.save()

    @contextmanager
    def expiring_after_the_check(self, made):
        """End the pending links' life between the post's locked check and its write. ``_rooms_actor``
        runs after ``authorize``, in the same ``store.lock`` section, before the append."""
        real = http_service.ApiHandler._rooms_actor
        jumps = []

        def actor(handler, ctx, role):
            if not jumps:
                jumps.append(role)
                self.expire_links(made)
            return real(handler, ctx, role)

        with patch.object(http_service.ApiHandler, '_rooms_actor', actor):
            yield jumps

    def reissue_again(self, made, key):
        """A second re-issue in one test: ``reissue`` keys every call ``web-reissue-none``, which replays."""
        status, answer = self.call('POST', '/v1/projects/north/interviews/%s/reissue' % made['interview']['id'],
                                   {}, self.cora, key=key)
        self.assertEqual(201, status, answer)
        return answer

    def post(self, made, kind, text, key, **fields):
        body = {'kind': kind, 'text': text, **fields}
        return self.call('POST', self.posts(made), body, self.cora, key=key)

    def link_state(self, made, link_id):
        with self.store.lock:
            record = next(record for record in self.service.state['interview_links'].values()
                          if record['id'] == link_id)
            return interview_links.status(self.service, record)

    def next_guest_sees_none_of(self, made, two, texts):
        """``two``'s guest binds: neither ``me.messages`` nor the transcript of their confirm holds ``texts``."""
        answer, morsel, _ = self.start(two)
        status, me, _ = self.me(two, morsel.value)
        self.assertEqual(200, status, me)
        for text in texts:
            self.assertNotIn(text, json.dumps(me), me)
        sequence = self.own_session(made, two, answer, morsel, 'next')
        status, body, _ = self.confirm_on(two, answer, morsel, sequence, 'g-confirm-next')
        self.assertEqual(200, status, body)
        self.assertIn('Summary: Second view.', body['transcript'])
        for text in texts:
            self.assertNotIn(text, body['transcript'])


class OneClockReadTests(Helpers, GuestCase):
    """n1: the link decided at the check is the link the line names; a link expiring after it changes nothing."""

    ACK = 'Thanks, noted for the second link.'
    SUMMARY = 'Written while the first link waited.'

    def test_an_ack_whose_link_expires_after_the_check_names_that_link_and_no_later_guest_sees_it(self):
        made, _answer, _cookie = self.answered()
        self.act('revoke', made)
        two = self.reissue(made, None, 201)
        with self.expiring_after_the_check(made) as jumps:
            status, body = self.post(made, 'ack', self.ACK, 'web-ack-expiring')
        self.assertEqual(['coordinator'], jumps)
        self.assertEqual(201, status, body)
        self.assertEqual(two['link']['id'], body['line'].get('session_link'), body)
        self.assertEqual('expired', self.link_state(made, two['link']['id']))
        written = [line for line in self.lines(made) if line['kind'] == 'ack']
        self.assertEqual([two['link']['id']], [line.get('session_link') for line in written])
        three = self.reissue_again(made, 'web-reissue-three')
        self.next_guest_sees_none_of(made, three, [self.ACK])

    def test_a_summary_whose_link_expires_after_the_check_names_that_link_and_no_later_guest_sees_it(self):
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        with self.expiring_after_the_check(made) as jumps:
            status, body = self.post(made, 'summary', self.SUMMARY, 'web-summary-expiring', drafts=[DRAFT])
        self.assertEqual(['coordinator'], jumps)
        self.assertEqual(201, status, body)
        self.assertEqual(made['link']['id'], body['line'].get('session_link'), body)
        self.assertEqual('expired', self.link_state(made, made['link']['id']))
        two = self.reissue(made, None, 201)
        self.next_guest_sees_none_of(made, two, [self.SUMMARY])


class NoLiveLinkAtTheCheckTests(Helpers, GuestCase):
    """n1: a link that is not live at the check: 409 NO_LIVE_LINK, nothing written, nothing for the next guest."""

    def assertRefusedAndUnwritten(self, made, kind, text, key, **fields):
        before = self.lines(made)
        status, body = self.post(made, kind, text, key, **fields)
        self.assertEqual(409, status, body)
        self.assertEqual(interview_links.NO_LIVE_LINK, body['error']['message'], body)
        self.assertEqual(before, self.lines(made))

    @contextmanager
    def expiring_before_the_locked_check(self, made):
        """End the link's life after the route's first check, before the locked one."""
        real = interview_links.interview_lock
        jumps = []

        @contextmanager
        def lock(folder, interview_id):
            if not jumps:
                jumps.append(interview_id)
                self.expire_links(made)
            with real(folder, interview_id):
                yield

        with patch.object(interview_links, 'interview_lock', lock):
            yield jumps

    def test_an_ack_on_an_expired_link_is_refused_and_unwritten(self):
        made, _answer, _cookie = self.answered()
        self.act('revoke', made)
        self.reissue(made, None, 201)
        self.expire_links(made)
        self.assertRefusedAndUnwritten(made, 'ack', 'Too late.', 'web-ack-late')
        three = self.reissue_again(made, 'web-reissue-three')
        self.next_guest_sees_none_of(made, three, ['Too late.'])

    def test_a_summary_whose_link_expires_before_the_locked_check_is_refused_and_unwritten(self):
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        with self.expiring_before_the_locked_check(made) as jumps:
            self.assertRefusedAndUnwritten(made, 'summary', 'Too late too.', 'web-summary-late',
                                           drafts=[DRAFT])
        self.assertEqual([made['interview']['id']], jumps)
        two = self.reissue(made, None, 201)
        self.next_guest_sees_none_of(made, two, ['Too late too.'])


class NoSessionNeverWrittenTests(Helpers, GuestCase):
    """n1: the route itself refuses an ack or summary whose checked link is None (409, nothing written),
    even if the check were ever to answer None instead of refusing. Added after the fix, for mutant M2c."""

    def test_an_ack_and_a_summary_with_no_checked_link_are_refused_and_unwritten(self):
        made, _answer, _cookie = self.answered()
        before = self.lines(made)
        with patch.object(interview_links, 'check_post_target', return_value=None):
            for kind, fields in (('ack', {}), ('summary', {'drafts': [DRAFT]})):
                with self.subTest(kind=kind):
                    status, body = self.post(made, kind, 'No session.', 'web-%s-none' % kind, **fields)
                    self.assertEqual(409, status, body)
                    self.assertEqual(interview_links.NO_LIVE_LINK, body['error']['message'], body)
        self.assertEqual(before, self.lines(made))


class LiveLinkIdTests(Helpers, GuestCase):
    """n1: an ordinary ack and summary still carry the live link's id, pending or bound."""

    def test_an_ack_and_a_summary_on_a_bound_link_carry_its_id(self):
        made, _answer, _cookie = self.answered()
        status, body = self.post(made, 'ack', 'Thanks.', 'web-ack-bound')
        self.assertEqual((201, made['link']['id']), (status, body['line'].get('session_link')), body)
        status, body = self.post(made, 'summary', 'One list.', 'web-summary-bound', drafts=[DRAFT])
        self.assertEqual((201, made['link']['id']), (status, body['line'].get('session_link')), body)

    def test_a_summary_on_a_pending_link_carries_its_id(self):
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        status, body = self.post(made, 'summary', 'Before you answer.', 'web-summary-pending',
                                 drafts=[DRAFT])
        self.assertEqual((201, made['link']['id']), (status, body['line'].get('session_link')), body)

    def test_a_note_and_a_question_carry_no_session(self):
        made, _answer, _cookie = self.answered()
        status, body = self.call('POST', self.posts(made),
                                 {'kind': 'note', 'points': {'Morning hand-over': {'status': 'covered', 'note': ''}}},
                                 self.cora, key='web-note-r4')
        self.assertEqual(201, status, body)
        self.assertNotIn('session_link', body['line'])


class PartialBatchLastSequenceTests(Helpers, GuestCase):
    """n3: the read's ``last_sequence`` follows ``batch_lines``, so no spurious "More messages"."""

    def test_before_the_marker_last_sequence_is_the_last_line_shown(self):
        made = self.partial()
        with patch.object(interview_links, 'complete_items', return_value=None):
            status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual(['question', 'answer', 'summary'], [line['kind'] for line in read['lines']])
        self.assertEqual(read['lines'][-1]['sequence'], read['last_sequence'], read)

    def test_once_the_marker_is_written_last_sequence_is_the_interviews(self):
        made = self.partial()
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual('items-complete', read['lines'][-1]['kind'])
        self.assertEqual(read['lines'][-1]['sequence'], read['last_sequence'], read)
        self.assertEqual(read['interview']['last_sequence'], read['last_sequence'], read)

    def test_a_paged_read_still_offers_the_lines_after_the_page(self):
        made = self.partial()
        with patch.object(interview_links, 'complete_items', return_value=None):
            status, read = self.call('GET', '/v1/projects/north/interviews/%s?since=0&limit=1'
                                     % made['interview']['id'], None, self.cora)
        self.assertEqual(200, status, read)
        self.assertEqual(['question'], [line['kind'] for line in read['lines']])
        self.assertEqual(3, read['last_sequence'], read)


if __name__ == '__main__':
    unittest.main()
