"""kittrial-5bb.673 step 3c: the guest's confirm and correction on S1's session, and completing the items.

The guest confirms the end summary and corrects it through S1's ONE guest entry point
(``interview_links.guest_request``), with S1's cookie, CSRF value and refusals. A confirm finishes the
link with its receipt in one widening, then writes the items and the completion marker, closes the
interview and saves ``items_complete_at``; the link's cookie ends with ``guest_cookie``'s path and
Secure (C1). Every guest write re-checks the link and the interview under ``store.lock`` in its own
section, so a revoke or a "Not them" after the route's first check writes nothing (C3). A finished
link whose items are not all written is completed on the next member read, after the reader check,
under the interview's lock and then ``store.lock``, once, and never while the switch is off; a
receipt that names another summary is a recovery fault, audited once and told to the inviter (C6).
"""
import json
import os
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import http_authority
import interview_links
import interview_store
from http_auth import token_hash
from test_interview_links_673_s3a import DRAFT, POINTS, Posting
from test_interview_links_guest import GuestCase

SECOND = {'kind': 'decision', 'title': 'One owner', 'text': 'One person owns the list.', 'point': 'Rates desk tools'}


class Confirming(Posting):
    """Helpers for the guest's end of an interview (a mixin of ``GuestCase``)."""

    def write(self, *args, **how):
        # Past the guest's write pacing (S1, ``GUEST_WRITE_INTERVAL``): each write here is a new step.
        self.clock.advance(interview_links.GUEST_WRITE_INTERVAL + 1)
        return super().write(*args, **how)

    def me(self, *args, **how):
        self.clock.advance(interview_links.GUEST_READ_INTERVAL + 1)
        return super().me(*args, **how)

    def summarised(self, drafts=(DRAFT,), key='web-summary-1', text='You want one list.'):
        """``answered()`` and a summary: ``(made, the bind's answer, the cookie, the summary's sequence)``."""
        made, answer, cookie = self.answered()
        return (made, answer, cookie) + (self.summary(made, drafts, key, text),)

    def summary(self, made, drafts=(DRAFT,), key='web-summary-2', text='You want one list.'):
        status, body = self.call('POST', self.posts(made), {'kind': 'summary', 'text': text, 'drafts': list(drafts)},
                                 self.cora, key=key)
        self.assertEqual(201, status, body)
        return body['line']['sequence']

    def confirm(self, made, answer, cookie, sequence, operation_id='g-confirm', **how):
        return self.write(made, cookie.value, 'confirm', {'summary_sequence': sequence, 'operation_id': operation_id},
                          csrf=answer['csrf'], **how)

    def correct(self, made, answer, cookie, text, operation_id):
        return self.write(made, cookie.value, 'correct', {'text': text, 'operation_id': operation_id},
                          csrf=answer['csrf'])

    def read(self, made, token=None):
        return self.call('GET', '/v1/projects/north/interviews/%s' % made['interview']['id'], None,
                         token if token is not None else self.cora)

    def kinds(self, made):
        return [line['kind'] for line in self.lines(made)]

    def snapshot(self, made):
        with self.store.lock:
            return dict(self.record(made)), self.lines(made), self.folder_record(made)


class ConfirmTests(Confirming, GuestCase):
    def test_a_confirm_finishes_the_link_writes_the_items_closes_the_interview_and_hands_over_a_transcript(self):
        made, answer, cookie, sequence = self.summarised(drafts=(DRAFT, SECOND))
        status, body, headers = self.confirm(made, answer, cookie, sequence)
        self.assertEqual(200, status, body)
        self.assertEqual({'link': made['link']['id'], 'state': 'finished', 'summary_sequence': sequence},
                         {key: body[key] for key in ('link', 'state', 'summary_sequence')})
        self.assertIn('Summary: You want one list.', body['transcript'])
        self.assertIn('Your answer: The list.', body['transcript'])
        for hidden in ('Hand-over list', 'One owner', 'drafts'):
            self.assertNotIn(hidden, body['transcript'])
        record = self.record(made)
        self.assertEqual(('finished', sequence, interview_store.drafts_digest([DRAFT, SECOND])),
                         (record['state'], record['confirmed_summary_sequence'], record['confirmed_drafts_digest']))
        self.assertIsNotNone(record['finished_at'])
        self.assertIsNotNone(record['items_complete_at'])
        self.assertIsNone(record['recovery_fault_at'])
        for field in ('bound_session_hash', 'bound_csrf', 'bind_nonce_hash', 'bind_nonce_until'):
            self.assertIsNone(record[field], field)
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'], self.kinds(made))
        self.assertEqual('closed', self.folder_record(made)['state'])
        items = [line for line in self.lines(made) if line['kind'] == 'item']
        self.assertEqual(['Hand-over list', 'One owner'], [item['title'] for item in items])
        self.assertEqual('answered by guest Desk trader, rates, invited by Cora Lee, binding confirmed by the '
                         'check code at %s' % record['binding_confirmed_at'], items[0]['provenance'])
        # The session ended with the confirm: the page's next read is told the interview is closed.
        self.assertRefused(self.me(made, cookie.value), 410, 'interview_closed')
        # The member's read serves the items at once.
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertFalse(read['preparing'])
        self.assertEqual(['Hand-over list', 'One owner'], [item['title'] for item in read['items']])
        self.assertEqual(sequence, read['confirmed_summary']['sequence'])

    def test_c1_the_confirm_ends_the_links_own_cookie_on_its_own_path_and_secure(self):
        made, answer, cookie, sequence = self.summarised()
        status, body, headers = self.confirm(made, answer, cookie, sequence)
        self.assertEqual(200, status, body)
        sent = headers.get('set-cookie', [])
        self.assertEqual(1, len(sent), sent)
        link_id = made['link']['id']
        parts = [part.strip() for part in sent[0].split(';')]
        self.assertEqual('orchestra_guest_%s=' % link_id, parts[0])
        self.assertIn('Path=/v1/interview/%s/' % link_id, parts)
        self.assertNotIn('Path=/', parts)
        self.assertIn('Secure', parts)
        self.assertIn('Max-Age=0', parts)
        self.assertIn('HttpOnly', parts)
        self.assertIn('SameSite=Strict', parts)
        self.assertEqual(interview_links.guest_cookie(link_id), sent[0])

    def test_the_summary_named_must_be_the_newest_and_a_refused_confirm_changes_nothing(self):
        made, answer, cookie, first = self.summarised()
        second = self.summary(made, (DRAFT, SECOND), text='You want one list and one owner.')
        before = self.snapshot(made)
        refused = self.confirm(made, answer, cookie, first)
        self.assertIn('The summary changed', self.assertRefused(refused, 409, 'summary_changed'))
        for bad in ('2', 0, -1, True, None):
            self.assertRefused(self.confirm(made, answer, cookie, bad, operation_id='g-bad'), 422, 'invalid_payload')
        self.assertRefused(self.confirm(made, answer, cookie, second, operation_id='service-x'), 422, 'invalid')
        self.assertRefused(self.write(made, cookie.value, 'confirm', {'summary_sequence': second,
                                                                       'operation_id': 'g-c'}, csrf='x' * 30),
                           403, 'guest_csrf_refused')
        self.assertEqual(before, self.snapshot(made))
        self.assertEqual(200, self.confirm(made, answer, cookie, second)[0])
        self.assertEqual(second, self.record(made)['confirmed_summary_sequence'])

    def test_with_no_summary_there_is_nothing_to_confirm(self):
        made, answer, cookie = self.answered()
        before = self.snapshot(made)
        self.assertRefused(self.confirm(made, answer, cookie, 2), 409, 'no_summary')
        self.assertEqual(before, self.snapshot(made))

    def test_a_confirm_takes_its_two_fields_only(self):
        made, answer, cookie, sequence = self.summarised()
        status, body, _ = self.write(made, cookie.value, 'confirm', {'summary_sequence': sequence,
                                                                     'operation_id': 'g-c', 'text': 'x'},
                                     csrf=answer['csrf'])
        self.assertEqual(422, status, body)
        self.assertEqual('bound', self.record(made)['state'])

    def test_a_retry_after_the_confirm_is_told_the_interview_is_closed(self):
        made, answer, cookie, sequence = self.summarised()
        self.assertEqual(200, self.confirm(made, answer, cookie, sequence)[0])
        after = self.snapshot(made)
        self.assertRefused(self.confirm(made, answer, cookie, sequence), 410, 'interview_closed')
        self.assertEqual(after, self.snapshot(made))

    def test_the_switch_off_suspends_the_confirm(self):
        made, answer, cookie, sequence = self.summarised()
        before = self.snapshot(made)
        self.backend.interview_links_enabled = False
        self.assertEqual(403, self.confirm(made, answer, cookie, sequence)[0])
        self.assertEqual(before, self.snapshot(made))

    def test_a_failed_save_of_the_confirm_takes_it_back_and_writes_no_item(self):
        made, answer, cookie, sequence = self.summarised()
        before = self.snapshot(made)
        with patch.object(self.store, '_write', side_effect=OSError(5, 'synthetic save failure')):
            status, body, headers = self.confirm(made, answer, cookie, sequence)
        self.assertEqual(500, status, body)
        self.assertNotIn('set-cookie', headers)
        self.assertEqual(before, self.snapshot(made))
        self.assertEqual(200, self.confirm(made, answer, cookie, sequence, operation_id='g-confirm-2')[0])

    def test_the_confirm_revokes_the_links_fenced_interviewer_credential_and_keeps_the_writer_record_trusted(self):
        status, agent = self.call('POST', '/v1/agents', {'name': 'Heron', 'working_directory': '/home/x/Heron',
                                                         'projects': ['north'], 'scopes': ['rooms']}, self.cora)
        self.assertEqual(201, status, agent)
        credential_id = agent['credential']['id']
        made, answer, cookie, sequence = self.summarised()
        with self.store.lock:
            self.record(made)['interviewer_credential_id'] = credential_id
            self.store.save()
        self.assertTrue(http_authority.is_fenced(self.service.state['credentials'][credential_id]))
        self.assertIsNot(True, self.service.state['credentials'][credential_id].get('revoked'))
        self.assertEqual(200, self.confirm(made, answer, cookie, sequence)[0])
        self.assertIs(True, self.service.state['credentials'][credential_id]['revoked'])
        stored = self.on_disk()
        self.assertIs(True, stored['fenced_credentials'][credential_id]['revoked'])
        self.assertNotIn(credential_id, stored['credentials'])
        raw = self.state_path.read_bytes()
        entry = http_authority.writer_entry(raw, os.stat(self.state_path))
        self.assertIsNotNone(http_authority.writer_trusted_entry(self.state_path, entry),
                             'the confirm\'s save keeps the writer record trusted')


class CorrectTests(Confirming, GuestCase):
    def test_a_correction_answers_the_summary_at_most_three_times_and_retries_replay(self):
        made, answer, cookie = self.answered()
        self.assertRefused(self.correct(made, answer, cookie, 'Not quite.', 'g-fix-0'), 409, 'no_summary')
        self.summary(made)
        for number in range(1, 4):
            status, body, _ = self.correct(made, answer, cookie, 'Fix %d.' % number, 'g-fix-%d' % number)
            self.assertEqual(200, status, body)
            self.assertEqual(('correction', 'guest:' + made['link']['id'], False),
                             (body['line']['kind'], body['line']['author']['id'], body['replayed']))
        status, body, _ = self.correct(made, answer, cookie, 'Fix 1.', 'g-fix-1')
        self.assertEqual((200, True), (status, body['replayed']), body)
        before = self.lines(made)
        self.assertIn('at most 3', self.assertRefused(self.correct(made, answer, cookie, 'Fix 4.', 'g-fix-4'),
                                                      409, 'correction_limit'))
        for text, code in (('', 'invalid'), ('   ', 'invalid'), ('x' * 4001, 'too_long'), (5, 'invalid')):
            self.assertRefused(self.correct(made, answer, cookie, text, 'g-fix-bad'), 422, code)
        self.assertEqual(before, self.lines(made))
        self.assertEqual(3, self.kinds(made).count('correction'))

    def test_the_store_refuses_a_correction_with_no_summary_and_a_fourth(self):
        made, _answer, _cookie = self.answered()
        folder, iid, link_id = self.files_root / 'north', made['interview']['id'], made['link']['id']
        with self.assertRaises(interview_store.Refusal) as caught:
            interview_store.guest_post(folder, iid, 'correction', 'No.', 'g-x', link_id, 'Guest')
        self.assertEqual((409, 'no_summary'), (caught.exception.status, caught.exception.code))
        self.summary(made)
        for number in range(3):
            interview_store.guest_post(folder, iid, 'correction', 'No %d.' % number, 'g-%d' % number, link_id, 'G')
        with self.assertRaises(interview_store.Refusal) as caught:
            interview_store.guest_post(folder, iid, 'correction', 'No.', 'g-4', link_id, 'Guest')
        self.assertEqual((409, 'correction_limit'), (caught.exception.status, caught.exception.code))

    def test_the_guest_and_the_member_see_the_correction_and_the_member_sees_it_unreviewed(self):
        made, answer, cookie, _sequence = self.summarised()
        self.assertEqual(200, self.correct(made, answer, cookie, 'It is two lists.', 'g-fix')[0])
        status, me, _ = self.me(made, cookie.value)
        self.assertEqual(200, status, me)
        self.assertEqual('correction', me['messages'][-1]['kind'])
        self.assertEqual('You want one list.', me['summary']['text'])
        self.assertNotIn('drafts', json.dumps(me))
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual(('correction', 'unreviewed'), (read['lines'][-1]['kind'], read['lines'][-1]['trust']))

    def test_me_shows_the_progress_and_the_summary_of_this_session_only(self):
        made, answer, cookie = self.answered()
        status, me, _ = self.me(made, cookie.value)
        self.assertEqual(('0 of 2 covered', None), (me['progress'], me['summary']), me)
        self.assertEqual(201, self.call('POST', self.posts(made), {
            'kind': 'note', 'points': {'Morning hand-over': {'status': 'covered', 'note': 'Done.'}}},
            self.cora, key='web-note')[0])
        sequence = self.summary(made)
        status, me, _ = self.me(made, cookie.value)
        self.assertEqual('1 of 2 covered', me['progress'])
        self.assertEqual({'sequence': sequence, 'revision': 1, 'text': 'You want one list.'},
                         {key: me['summary'][key] for key in ('sequence', 'revision', 'text')})
        # A re-issued link's guest does not see the earlier session's summary, and is never asked to
        # confirm it.
        _status, two = self.act('reissue', made, expect=201)
        _answer, morsel, _headers = self.start(two)
        status, me, _ = self.me(two, morsel.value)
        self.assertEqual(200, status, me)
        self.assertIsNone(me['summary'])
        self.assertRefused(self.write(two, morsel.value, 'confirm', {'summary_sequence': sequence,
                                                                      'operation_id': 'g-old'},
                                      csrf=me['csrf']), 409, 'no_summary')
        # Once this session's guest has answered and a member summarises again, that summary is theirs.
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'Anything else?'},
                                        self.cora, key='web-question-2')[0])
        self.assertEqual(200, self.write(two, morsel.value, 'answer', {'text': 'No.', 'operation_id': 'g-a2'},
                                         csrf=me['csrf'])[0])
        newer = self.summary(made, key='web-summary-3', text='You want one list, still.')
        status, me, _ = self.me(two, morsel.value)
        self.assertEqual(newer, me['summary']['sequence'])
        self.assertEqual(200, self.write(two, morsel.value, 'confirm', {'summary_sequence': newer,
                                                                         'operation_id': 'g-new'},
                                         csrf=me['csrf'])[0])


class GuestWriteRaceTests(Confirming, GuestCase):
    """C3: a revoke or a "Not them" that lands after the guest route's first check and before its
    write. The hook runs it as the route takes the interview's outer lock (``_guest_post_lock``):
    after its first ``store.lock`` check, before ``guest_request``'s section. The write is refused
    with S1's 410 and nothing is written: no line, no finished link, no item."""

    def raced(self, action, intruder):
        made, answer, cookie, sequence = self.summarised()
        real = interview_links.interview_lock
        fired = []

        def hooked(folder, interview_id):
            if not fired:
                fired.append(intruder)
                self.act(intruder, made)
            return real(folder, interview_id)

        before = self.lines(made)
        with patch.object(interview_links, 'interview_lock', side_effect=hooked):
            if action == 'confirm':
                got = self.confirm(made, answer, cookie, sequence)
            else:
                got = self.correct(made, answer, cookie, 'Not quite.', 'g-race')
        self.assertEqual([intruder], fired)
        self.assertRefused(got, 410, 'interview_closed')
        self.assertEqual(before, self.lines(made), (action, intruder))
        record = self.record(made)
        self.assertEqual(('revoked', None, None), (record['state'], record['confirmed_summary_sequence'],
                                                   record['items_complete_at']))

    def test_a_revoke_between_the_check_and_the_write(self):
        for action in ('confirm', 'correct'):
            with self.subTest(action=action):
                self.raced(action, 'revoke')

    def test_a_not_them_between_the_check_and_the_write(self):
        for action in ('confirm', 'correct'):
            with self.subTest(action=action):
                self.raced(action, 'not-them')

    def test_after_the_confirm_no_revoke_not_them_or_reissue_lands(self):
        made, answer, cookie, sequence = self.summarised()
        self.assertEqual(200, self.confirm(made, answer, cookie, sequence)[0])
        after = self.snapshot(made)
        for action in ('revoke', 'not-them', 'reissue'):
            self.act(action, made, expect=409)
        self.assertEqual(after, self.snapshot(made))


class CompletionTests(Confirming, GuestCase):
    """C6: the next member read completes a finished link whose items are not all written."""

    def stalled(self, drafts=(DRAFT, SECOND), where='add_items'):
        """A confirm whose item step failed at ``where``: the link is finished, its receipt incomplete."""
        made, answer, cookie, sequence = self.summarised(drafts=drafts)
        with patch.object(interview_store, where, side_effect=OSError(5, 'synthetic folder failure')):
            status, body, headers = self.confirm(made, answer, cookie, sequence)
        self.assertEqual((200, 'finished'), (status, body['state']), body)
        self.assertEqual(1, len(headers.get('set-cookie', [])))
        record = self.record(made)
        self.assertEqual(('finished', None), (record['state'], record['items_complete_at']))
        return made, sequence

    def test_a_stalled_confirm_is_completed_by_the_next_members_read(self):
        made, _sequence = self.stalled()
        self.assertEqual(['question', 'answer', 'summary'], self.kinds(made))
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertFalse(read['preparing'])
        self.assertEqual(['Hand-over list', 'One owner'], [item['title'] for item in read['items']])
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'], self.kinds(made))
        self.assertEqual('closed', self.folder_record(made)['state'])
        self.assertIsNotNone(self.record(made)['items_complete_at'])
        after = self.snapshot(made)
        self.assertEqual(200, self.read(made)[0])
        self.assertEqual(after, self.snapshot(made))

    def test_a_confirm_that_stopped_before_the_close_is_completed_without_a_second_item(self):
        made, _sequence = self.stalled(where='close')
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'], self.kinds(made))
        self.assertEqual('open', self.folder_record(made)['state'])
        self.assertEqual(200, self.read(made)[0])
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'], self.kinds(made))
        self.assertEqual('closed', self.folder_record(made)['state'])
        self.assertIsNotNone(self.record(made)['items_complete_at'])

    def test_nothing_is_completed_while_the_switch_is_off(self):
        made, _sequence = self.stalled()
        self.backend.interview_links_enabled = False
        before = self.snapshot(made)
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual((True, None), (read['preparing'], read['items']))
        self.assertEqual(before, self.snapshot(made))
        self.backend.interview_links_enabled = True
        self.assertEqual(200, self.read(made)[0])
        self.assertIsNotNone(self.record(made)['items_complete_at'])

    def test_a_read_refused_by_the_reader_check_completes_nothing(self):
        made, _sequence = self.stalled()
        before = self.snapshot(made)
        for who in (self.carl, self.vera, self.nora):
            self.assertIn(self.read(made, who)[0], (403, 404))
        self.assertEqual(before, self.snapshot(made))

    def test_two_reads_complete_it_once(self):
        made, _sequence = self.stalled()
        real = interview_links.interview_lock
        fired = []

        def hooked(folder, interview_id):
            # The first read found the receipt incomplete; another read completes it before this one
            # takes the lock. This one must find it complete under the lock and write nothing.
            if not fired:
                fired.append(1)
                self.assertEqual(200, self.read(made, self.olive)[0])
            return real(folder, interview_id)

        with patch.object(interview_links, 'interview_lock', side_effect=hooked):
            with self.counting() as writes:
                status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual([1], fired)
        self.assertEqual(1, len(writes), 'one completion saved, by the read that won')
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'], self.kinds(made))

    def test_two_concurrent_reads_complete_it_once(self):
        made, _sequence = self.stalled()
        answers = []

        def reader(token):
            answers.append(self.read(made, token)[0])

        with self.counting() as writes:
            threads = [threading.Thread(target=reader, args=(token,)) for token in (self.cora, self.olive)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
        self.assertEqual([200, 200], answers)
        self.assertEqual(1, len(writes))
        self.assertEqual(['question', 'answer', 'summary', 'item', 'item', 'items-complete'], self.kinds(made))

    def test_a_receipt_of_another_summary_is_a_recovery_fault_audited_once_and_told_to_the_inviter(self):
        made, _sequence = self.stalled()
        with self.store.lock:
            self.record(made)['confirmed_drafts_digest'] = '0' * 64
            self.store.save()
        for _ in range(2):
            status, read = self.read(made)
            self.assertEqual(200, status, read)
            self.assertEqual(['recovery_fault'], [notice['kind'] for notice in read['notices']])
            self.assertTrue(read['preparing'])
        self.assertEqual(['question', 'answer', 'summary'], self.kinds(made))
        record = self.record(made)
        self.assertIsNotNone(record['recovery_fault_at'])
        self.assertIsNone(record['items_complete_at'])
        faults = self.audit('interviews.recovery')
        self.assertEqual(1, len(faults), faults)
        self.assertEqual(('damaged', 'north'), (faults[0]['outcome'], faults[0]['project_id']))
        self.assertIn(made['interview']['id'], faults[0]['reason'])
        # Only the inviter is told.
        status, read = self.read(made, self.olive)
        self.assertEqual([], read['notices'])

    def test_the_incomplete_receipt_is_kept_by_the_pruner(self):
        made, _sequence = self.stalled()
        with self.store.lock:
            interview_links._prune_links(self.service)
            self.assertIn(token_hash(made['token']), self.service.state['interview_links'])


class PageTests(unittest.TestCase):
    """The guest's page and the member's page, with the browser DOM shim (tests/web_interview_guest.mjs)."""

    def run_page(self, scenario):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        tests = Path(__file__).resolve().parent
        done = subprocess.run([node, str(tests / 'web_interview_guest.mjs'), (tests / 'web_dom_shim.mjs').as_uri(),
                               (tests.parent / 'web' / 'js' / 'app.js').as_uri(), scenario],
                              capture_output=True, text=True, timeout=45)
        self.assertEqual(0, done.returncode, done.stderr)

    def test_the_guest_reads_the_summary_as_text_and_confirms_it_and_gets_the_transcript(self):
        self.run_page('confirm')

    def test_the_guest_sends_a_fix(self):
        self.run_page('correct')

    def test_the_member_sees_the_notice_the_confirmed_summary_and_whole_items_and_accepts_one(self):
        self.run_page('member-items')


if __name__ == '__main__':
    unittest.main()
