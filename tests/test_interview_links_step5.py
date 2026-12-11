"""The member's hand-run interview through HTTP."""
import sys
from pathlib import Path
from unittest.mock import patch

_KIT = Path(__file__).resolve().parents[1]
for _entry in (str(_KIT), str(_KIT / 'tests')):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import interview_links
from test_interview_links_guest import GuestCase


class HandInterviewTests(GuestCase):
    def test_g21_a_member_question_reaches_the_guest_and_uses_the_members_own_identity(self):
        made = self.create()
        answer, cookie, _headers = self.start(made)
        path = '/v1/projects/north/interviews/' + made['interview']['id'] + '/posts'
        body = {'kind': 'question', 'text': 'What should change?'}
        self.assertEqual(403, self.call('POST', path, body, self.carl, key='web-hand-denied')[0])
        code, posted = self.call('POST', path, body, self.cora, key='web-hand-first')
        self.assertEqual(201, code, posted)
        self.assertEqual(self.ids['cora'], posted['line']['author']['id'])
        self.assertEqual(200, self.call('POST', path, body, self.cora, key='web-hand-first')[0])
        self.assertEqual(409, self.call('POST', path, body, self.cora, key='web-hand-second')[0])
        self.assertEqual(body['text'], self.me(made, cookie.value)[1]['open_question']['text'])
        status, written, _ = self.write(made, cookie.value, 'answer', {'text': 'The handover.',
                                        'operation_id': 'guest-answer'}, csrf=answer['csrf'])
        self.assertEqual(200, status, written)
        self.assertEqual('The handover.', written['line']['text'])
        self.assertEqual('guest', written['line']['author']['role'])

    def test_a_hand_question_respects_the_switch_and_refuses_other_kinds(self):
        made = self.create()
        path = '/v1/projects/north/interviews/' + made['interview']['id'] + '/posts'
        self.assertEqual(422, self.call('POST', path, {'kind': 'answer', 'text': 'Question?'},
                                        self.cora, key='not-a-question')[0])
        self.backend.interview_links_enabled = False
        self.assertEqual(403, self.call('POST', path, {'kind': 'question', 'text': 'Question?'},
                                        self.cora, key='interviews-off')[0])

    def test_guest_post_takes_the_outer_lock_after_its_cookie_and_csrf_checks(self):
        made = self.create()
        answer, cookie, _ = self.start(made)
        with patch.object(interview_links, 'interview_lock', wraps=interview_links.interview_lock) as lock:
            self.assertEqual(403, self.write(made, cookie.value, 'pause', {'operation_id': 'op-lock-check'},
                                            csrf='different')[0])
            lock.assert_not_called()
            self.assertEqual(200, self.write(made, cookie.value, 'pause', {'operation_id': 'op-lock-check'},
                                            csrf=answer['csrf'])[0])
            self.assertEqual(1, lock.call_count)

    def test_g_should5_member_question_refused_on_finished_interview(self):
        from http_auth import now_iso
        made = self.create(check_code=False)
        self.start(made)
        with self.store.lock:
            record = self.record(made)
            record.update(state='finished', finished_at=now_iso(self.clock()),
                          confirmed_summary_sequence=1, confirmed_drafts_digest='0' * 64,
                          bound_session_hash=None, bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None)
            interview_links.check_record(record)
            self.store.save()
        path = '/v1/projects/north/interviews/' + made['interview']['id'] + '/posts'
        status, body = self.call('POST', path, {'kind': 'question', 'text': 'Too late?'},
                                 self.cora, key='post-after-finish')
        self.assertEqual(409, status, body)
        self.assertEqual([], self.lines(made))
