"""kittrial-5bb.673 S2 stack r2: REQUEST CHANGES 01a298b7 (agy's review of 87dbe03c, F1-F5).

F1 (MUST, security): a re-issue is refused while ANY link of the interview is finished, not only when
the caller names it. After a stalled confirm (the link finished, its items not all written, the folder
still open), a re-issue with no ``link_id`` or naming an older revoked link used to file a live link:
it cleared the binding confirmation, showed the new guest the finished summary, and a "Not them" on it
let the next member read write items into an interview closed as "Not them".

F2 (MUST): the member's page lists only the interview's messages; the service's item lines and the
completion marker (which has no author) are not messages, and a note is shown by its points.

F3 (SHOULD, security): a re-issued link's guest may correct only a summary of their own session (the
one ``summary_to_confirm`` names), as for confirm: otherwise 409 ``no_summary`` and nothing is written.

F4 (SHOULD): a recovery fault is shown to every reader of the interview (``recovery_fault``), not only
the inviter's notices, and the read still answers 200 (S1 g12); a newer summary found while completing
the items (``add_items``' 409 ``summary_changed``) is a recovery fault, not a stall.

F5 (notes): ``interview_store.current_item`` is public; a re-issue racing a guest's confirm or correct,
and a race against an accept's intent/cancel, are pinned; an item line's stable id must name the
interview whose folder holds it (on write and on read).
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import interview_links
import interview_store
import rooms
from test_interview_links_673_s3a import CORA, DRAFT
# The modules, not their test classes: a class imported here would run again in this module.
import test_interview_links_673_s3b as s3b
import test_interview_links_673_s3c as s3c
from test_interview_links_guest import GuestCase

TESTS = Path(__file__).resolve().parent
OTHER_INTERVIEW = 'iv-' + 'f' * 12


SECOND = s3c.SECOND


class Helpers(s3c.Confirming):
    stalled = s3c.CompletionTests.stalled

    def folder(self):
        return self.files_root / 'north'

    def links_of(self, made):
        with self.store.lock:
            return sorted((dict(record) for record in self.service.state['interview_links'].values()
                           if record['interview_id'] == made['interview']['id']), key=lambda record: record['id'])

    def everything(self, made):
        """The interview's link records, its lines and its folder record."""
        return self.links_of(made), self.lines(made), self.folder_record(made)

    def reissue(self, made, link_id, expect):
        status, answer = self.call('POST', '/v1/projects/north/interviews/%s/reissue' % made['interview']['id'],
                                   {} if link_id is None else {'link_id': link_id}, self.cora,
                                   key='web-reissue-%s' % (link_id or 'none'))
        self.assertEqual(expect, status, answer)
        return answer

    def guest_turn(self, made, two, key):
        """Link ``two`` binds, a member asks, its guest answers: ``(the bind's answer, the cookie)``."""
        answer, morsel, _ = self.start(two)
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'And then?'},
                                        self.cora, key='web-question-' + key)[0])
        status, body, _ = self.write(two, morsel.value, 'answer', {'text': 'Then the list.', 'operation_id': 'g-' + key},
                                     csrf=answer['csrf'])
        self.assertEqual(200, status, body)
        return answer, morsel


class ReissueOnAFinishedInterviewTests(Helpers, GuestCase):
    """F1: no re-issue while any link of the interview is finished, whatever ``link_id`` names."""

    def assertRefusedAndUnchanged(self, made, link_id):
        before = self.everything(made)
        self.assertIsNotNone(before[2]['binding_confirmed_at'])
        answer = self.reissue(made, link_id, 409)
        self.assertEqual(interview_links.FINISHED_LINK, answer['error']['message'], answer)
        self.assertEqual(before, self.everything(made))

    def test_a_reissue_without_a_link_id_after_a_stalled_confirm(self):
        made, _sequence = self.stalled()
        self.assertEqual('open', self.folder_record(made)['state'])
        self.assertRefusedAndUnchanged(made, None)

    def test_a_reissue_naming_an_older_revoked_link_after_a_stalled_confirm(self):
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        self.act('revoke', made)
        two = self.act('reissue', made, expect=201)[1]
        answer, morsel = self.guest_turn(made, two, 'two')
        sequence = self.summary(made, drafts=(DRAFT, SECOND), key='web-summary-two')
        with patch.object(interview_store, 'add_items', side_effect=OSError(5, 'synthetic folder failure')):
            status, body, _ = self.write(two, morsel.value, 'confirm', {'summary_sequence': sequence,
                                                                        'operation_id': 'g-confirm-two'},
                                         csrf=answer['csrf'])
        self.assertEqual((200, 'finished'), (status, body['state']), body)
        states = {record['id']: record['state'] for record in self.links_of(made)}
        self.assertEqual({made['link']['id']: 'revoked', two['link']['id']: 'finished'}, states)
        self.assertRefusedAndUnchanged(made, made['link']['id'])

    def test_the_not_them_chain_cannot_start(self):
        """agy's chain: re-issue, bind the new link, "Not them" on it, then a member read. The re-issue
        is refused, the finished link cannot be ended, and the read completes the confirmed link's own
        items: no item is ever written into an interview closed as "Not them"."""
        made, _sequence = self.stalled()
        self.reissue(made, None, 409)
        self.assertEqual([made['link']['id']], [record['id'] for record in self.links_of(made)])
        for action in ('not-them', 'revoke'):
            self.act(action, made, expect=409)
        status, read = self.read(made)
        self.assertEqual(200, status, read)
        self.assertEqual(['Hand-over list', 'One owner'], [item['title'] for item in read['items']])
        record = self.record(made)
        self.assertEqual(('finished', None), (record['state'], record['revoked_by']))
        self.assertIsNotNone(record['items_complete_at'])


class MemberPageTests(unittest.TestCase):
    """F2 and F4 on the member's page (tests/web_interview_guest.mjs, new scenarios only)."""

    def run_page(self, scenario):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_interview_guest.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
                               (TESTS.parent / 'web' / 'js' / 'app.js').as_uri(), scenario],
                              capture_output=True, text=True, timeout=45)
        self.assertEqual(0, done.returncode, done.stderr)

    def test_f2_a_confirmed_interviews_page_lists_its_messages_with_its_item_lines_and_marker(self):
        self.run_page('member-lines')

    def test_f4_every_reader_sees_a_recovery_fault(self):
        self.run_page('member-recovery-fault')


class ReissuedCorrectTests(Helpers, GuestCase):
    """F3: a re-issued link's guest corrects only a summary of their own session."""

    def test_a_correction_with_no_summary_of_this_session_is_refused_and_writes_nothing(self):
        made, _answer, _cookie, _sequence = self.summarised()
        two = self.act('reissue', made, expect=201)[1]
        answer, morsel, _ = self.start(two)
        before = self.lines(made)
        got = self.write(two, morsel.value, 'correct', {'text': 'Not quite.', 'operation_id': 'g-fix-1'},
                         csrf=answer['csrf'])
        self.assertRefused(got, 409, 'no_summary')
        self.assertEqual(before, self.lines(made))
        # Once this session has a summary, the guest corrects it.
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'Anything else?'},
                                        self.cora, key='web-question-2')[0])
        self.assertEqual(200, self.write(two, morsel.value, 'answer', {'text': 'No.', 'operation_id': 'g-a2'},
                                         csrf=answer['csrf'])[0])
        self.summary(made, key='web-summary-3', text='You want one list, still.')
        status, body, _ = self.write(two, morsel.value, 'correct', {'text': 'Two lists.', 'operation_id': 'g-fix-2'},
                                     csrf=answer['csrf'])
        self.assertEqual(200, status, body)
        self.assertEqual(('correction', two['link']['id']), (body['line']['kind'], body['line']['link_id']))


class ReissueWithoutLinkIdSessionTests(Helpers, GuestCase):
    """Found in r2 (G14, beside agy F1 and F3): a link filed by a re-issue with no ``link_id``, after the
    earlier link was revoked, has ``reissued_from`` None. Its guest must still confirm or correct only
    a summary of their own session, never the earlier guest's."""

    def test_after_a_revoke_and_a_reissue_without_link_id_the_earlier_summary_is_not_this_guests(self):
        made, _answer, _cookie, sequence = self.summarised()
        self.act('revoke', made)
        two = self.reissue(made, None, 201)
        self.assertIsNone(two['link']['reissued_from'])
        answer, morsel, _ = self.start(two)
        status, me, _ = self.me(two, morsel.value)
        self.assertEqual(200, status, me)
        self.assertIsNone(me['summary'])
        before = self.everything(made)
        self.assertRefused(self.write(two, morsel.value, 'confirm', {'summary_sequence': sequence,
                                                                      'operation_id': 'g-old'},
                                      csrf=answer['csrf']), 409, 'no_summary')
        self.assertRefused(self.write(two, morsel.value, 'correct', {'text': 'Not quite.', 'operation_id': 'g-fix'},
                                      csrf=answer['csrf']), 409, 'no_summary')
        self.assertEqual(before, self.everything(made))
        # This session's own summary is confirmed as usual.
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'Anything else?'},
                                        self.cora, key='web-question-2')[0])
        self.assertEqual(200, self.write(two, morsel.value, 'answer', {'text': 'No.', 'operation_id': 'g-a2'},
                                         csrf=answer['csrf'])[0])
        newer = self.summary(made, key='web-summary-3', text='You want one list, still.')
        status, body, _ = self.write(two, morsel.value, 'confirm', {'summary_sequence': newer, 'operation_id': 'g-new'},
                                     csrf=answer['csrf'])
        self.assertEqual((200, newer), (status, body.get('summary_sequence')), body)


class RecoveryFaultTests(Helpers, GuestCase):
    """F4: the fault reaches every reader; a newer summary while completing is a fault."""

    def test_every_reader_sees_the_recovery_fault_and_the_read_stays_200(self):
        made, _sequence = self.stalled()
        with self.store.lock:
            self.record(made)['confirmed_drafts_digest'] = '0' * 64
            self.store.save()
        for who in (self.cora, self.olive):
            status, read = self.read(made, who)
            self.assertEqual(200, status, read)
            self.assertTrue(read['preparing'])
            self.assertIn('recovery_fault', read)
            fault = read['recovery_fault']
            self.assertIsNotNone(fault, read)
            self.assertEqual(made['link']['id'], fault['link_id'])
            self.assertEqual(self.record(made)['recovery_fault_at'], fault['since'])
            self.assertIn('Ask an operator', fault['message'])

    def test_no_fault_no_field(self):
        made, _sequence = self.stalled()
        status, read = self.read(made, self.olive)
        self.assertEqual(200, status, read)
        self.assertIn('recovery_fault', read)
        self.assertIsNone(read['recovery_fault'])
        self.assertFalse(read['preparing'])

    def test_a_newer_summary_found_while_completing_is_a_recovery_fault_not_a_stall(self):
        made, sequence = self.stalled()
        # A summary after the confirmed one (only a hand edit can write it: the routes refuse every
        # post once the link is finished).
        interview_store.post_summary(self.folder(), made['interview']['id'], 'Another summary.', [DRAFT],
                                     'tamper-summary', CORA)
        kinds = self.kinds(made)
        for _ in range(2):
            status, read = self.read(made, self.olive)
            self.assertEqual(200, status, read)
            self.assertTrue(read['preparing'])
            self.assertIsNotNone(read.get('recovery_fault'), read)
        self.assertEqual(kinds, self.kinds(made))
        record = self.record(made)
        self.assertIsNotNone(record['recovery_fault_at'])
        self.assertIsNone(record['items_complete_at'])
        faults = self.audit('interviews.recovery')
        self.assertEqual(1, len(faults), faults)
        self.assertEqual('damaged', faults[0]['outcome'])
        self.assertIn('summary=%d' % sequence, faults[0]['reason'])

    def test_a_folder_that_cannot_be_written_is_still_a_stall(self):
        made, _sequence = self.stalled()
        with patch.object(interview_store, 'add_items', side_effect=OSError(5, 'synthetic folder failure')):
            status, read = self.read(made, self.olive)
        self.assertEqual(200, status, read)
        self.assertIn('recovery_fault', read)
        self.assertIsNone(read['recovery_fault'])
        self.assertIsNone(self.record(made)['recovery_fault_at'])
        self.assertEqual([], self.audit('interviews.recovery'))


class StoreBoundaryTests(Helpers, GuestCase):
    """F5 (1) and (4)."""

    def test_the_current_item_is_public_and_the_routes_use_it(self):
        self.assertTrue(callable(getattr(interview_store, 'current_item', None)))
        source = (TESTS.parent / 'http_service.py').read_text(encoding='utf-8')
        self.assertNotIn('interview_store._current_item', source)

    def completed_item(self):
        made, answer, cookie, sequence = self.summarised(drafts=(DRAFT, SECOND))
        self.assertEqual(200, self.confirm(made, answer, cookie, sequence)[0])
        lines = self.lines(made)
        item = next(line for line in lines if line['kind'] == 'item')
        source = item['source_summary_sequence']
        foreign = dict(item, sequence=lines[-1]['sequence'] + 1, operation_id='tamper-item-1',
                       stable_id='%s#%d:7' % (OTHER_INTERVIEW, source),
                       evidence=rooms.interview_evidence(OTHER_INTERVIEW, source))
        return made, lines, foreign

    def test_an_item_line_naming_another_interview_is_never_written(self):
        made, lines, foreign = self.completed_item()
        with self.assertRaises(ValueError):
            interview_store._append(self.folder(), made['interview']['id'], foreign, interview_store._limits(None))
        self.assertEqual(lines, self.lines(made))

    def test_an_item_line_naming_another_interview_is_damaged_on_read(self):
        made, _lines, foreign = self.completed_item()
        segment = interview_store._segments(self.folder(), made['interview']['id'])[-1][1]
        with open(segment, 'ab') as handle:
            handle.write(json.dumps(foreign, ensure_ascii=False, sort_keys=True).encode('utf-8') + b'\n')
        with self.assertRaises(interview_store.Refusal) as caught:
            interview_store.load_lines(self.folder(), made['interview']['id'])
        self.assertEqual((500, 'damaged'), (caught.exception.status, caught.exception.code))


class ReissueGuestWriteRaceTests(Helpers, GuestCase):
    """F5 (2), pins: a re-issue naming the bound link lands after the guest route's first check and
    before its write (the hook of s3c's ``GuestWriteRaceTests``). The write is refused with S1's 410
    and writes nothing; the old link is revoked and the new one is pending."""

    def raced(self, action):
        made, answer, cookie, sequence = self.summarised()
        real = interview_links.interview_lock
        fired = []

        def hooked(folder, interview_id):
            if not fired:
                fired.append(self.act('reissue', made, expect=201)[1])
            return real(folder, interview_id)

        before = self.lines(made)
        with patch.object(interview_links, 'interview_lock', side_effect=hooked):
            if action == 'confirm':
                got = self.confirm(made, answer, cookie, sequence)
            else:
                got = self.correct(made, answer, cookie, 'Not quite.', 'g-race')
        self.assertEqual(1, len(fired))
        self.assertRefused(got, 410, 'interview_closed')
        self.assertEqual(before, self.lines(made))
        record = self.record(made)
        self.assertEqual(('revoked', None, None), (record['state'], record['confirmed_summary_sequence'],
                                                   record['items_complete_at']))
        states = {item['id']: item['state'] for item in self.links_of(made)}
        self.assertEqual({made['link']['id']: 'revoked', fired[0]['link']['id']: 'pending'}, states)

    def test_a_reissue_between_the_check_and_the_write_of_a_confirm(self):
        self.raced('confirm')

    def test_a_reissue_between_the_check_and_the_write_of_a_correct(self):
        self.raced('correct')


class IntentCancelRaceTests(s3b.ItemsHttp, GuestCase):
    """F5 (2), pin: s3b's ``FinishedLinkRaceTests`` race against an accept's intent/cancel."""

    ACTIONS = s3b.FinishedLinkRaceTests.ACTIONS
    race = s3b.FinishedLinkRaceTests.race
    assertAllRefused = s3b.FinishedLinkRaceTests.assertAllRefused

    def test_between_the_check_and_the_write_of_an_intent_cancel(self):
        made = self.finished()
        self.backend.fail_native = 'requirements.create'
        self.assertEqual(503, self.decide(made, self.req, 'accept', {})[0])
        self.backend.fail_native = None
        answers = []
        real = interview_links.interview_lock

        def hooked(folder, interview_id):
            if not answers:
                answers.extend(self.race(made))
            return real(folder, interview_id)

        with patch.object(interview_links, 'interview_lock', side_effect=hooked):
            status, answer = self.decide(made, self.req, 'intent/cancel', {'reason': 'Start over.'})
        self.assertAllRefused(made, answers)
        self.assertEqual(200, status, answer)


if __name__ == '__main__':
    unittest.main()
