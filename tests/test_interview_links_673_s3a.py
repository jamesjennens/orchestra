"""kittrial-5bb.673 step 3a: the interviewer's ack, note and summary on S1's seams.

The store's new line kinds are validated on write by public ``interview_store`` writers with the
design's limits, and on read by the guarded parse (C5). The member posts route takes the four
kinds under ONE authority, ``interviews.invite`` plus the reader check (Q2). Every interviewer post
re-checks, under ``store.lock`` in the same section as its append, that the interview is open and
has a live link, so a revoke or a "Not them" that lands after the route's first check appends
nothing (C3). The guest never sees a note or a summary's draft items.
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

import interview_links
import interview_store
from rooms import Refusal
from test_interview_links_guest import GuestCase

CORA = {'id': 'usr_00000000000000c0', 'name': 'Cora Lee', 'role': 'coordinator'}
POINTS = ['Morning hand-over', 'Rates desk tools']
DRAFT = {'kind': 'requirement', 'title': 'Hand-over list', 'text': 'Keep one list for the hand-over.',
         'point': 'Morning hand-over'}


def guest_line(sequence, kind, text, link_id='il-00000000000a'):
    return {'schema_version': 1, 'sequence': sequence, 'operation_id': 'g-%d' % sequence, 'kind': kind,
            'author': {'id': 'guest:' + link_id, 'name': 'Guest', 'role': 'guest'}, 'link_id': link_id,
            'created_at': '2026-12-16T10:00:00Z', 'text': text}


class StoreCase(unittest.TestCase):
    """An interview folder with a brief of two points, a question and a guest answer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / 'north'
        self.project.mkdir()
        made = interview_store.create(self.project, CORA, 'Desk trader', 'We want your view.')
        self.iid = made['id']
        interview_store.set_brief(self.project, self.iid, 'Ask about the hand-over.', POINTS)
        interview_store.post_question(self.project, self.iid, 'What changes?', 'q-1', CORA)
        interview_store.guest_post(self.project, self.iid, 'answer', 'The list.', 'a-1',
                                   'il-00000000000a', 'Guest')

    def lines(self):
        return interview_store.load_lines(self.project, self.iid)

    def refused(self, status, code, call, *args):
        before = self.lines()
        with self.assertRaises(Refusal) as caught:
            call(self.project, self.iid, *args)
        self.assertEqual((status, code), (caught.exception.status, caught.exception.code), caught.exception)
        self.assertEqual(before, self.lines(), 'a refused post appends nothing')

    def note(self, status='covered', note='Talked it through.', point='Morning hand-over'):
        return {point: {'status': status, 'note': note}}


class NewKindsStoredAndReadTests(StoreCase):
    def test_ack_note_and_summary_are_written_and_read_back_through_the_guarded_parse(self):
        ack = interview_store.post_ack(self.project, self.iid, 'Thanks, that helps.', 'k-ack', CORA)
        note = interview_store.post_note(self.project, self.iid, self.note(), 'k-note', CORA)
        summary = interview_store.post_summary(self.project, self.iid, 'You want one list.', [DRAFT],
                                               'k-summary', CORA)
        self.assertEqual(['question', 'answer', 'ack', 'note', 'summary'], [line['kind'] for line in self.lines()])
        self.assertEqual(1, summary['revision'])
        self.assertEqual(interview_store.drafts_digest([DRAFT]), summary['drafts_digest'])
        self.assertEqual(self.lines()[2:], [{k: v for k, v in line.items() if k != 'replayed'}
                                            for line in (ack, note, summary)])
        self.assertEqual(5, interview_store.read_interview(self.project, self.iid)['last_sequence'])

    def test_a_damaged_stored_note_or_summary_is_refused_as_a_damaged_question_is(self):
        interview_store.post_note(self.project, self.iid, self.note(), 'k-note', CORA)
        segment = next(self.project.joinpath('.interviews', self.iid).glob('*.jsonl'))
        good = segment.read_bytes()
        for damage in ({'kind': 'note', 'points': {'Morning hand-over': {'status': 'done', 'note': ''}}},
                       {'kind': 'note', 'points': {}},
                       {'kind': 'summary', 'text': 'S', 'revision': 1, 'drafts': [DRAFT],
                        'drafts_digest': '0' * 64}):
            line = {'schema_version': 1, 'sequence': 4, 'operation_id': 'k-bad', 'author': CORA,
                    'created_at': '2026-12-16T10:00:00Z'}
            line.update(damage)
            segment.write_bytes(good + json.dumps(line).encode() + b'\n')
            with self.assertRaises(Refusal) as caught:
                self.lines()
            self.assertEqual((500, 'damaged'), (caught.exception.status, caught.exception.code), damage)
        segment.write_bytes(good)
        self.assertEqual(3, len(self.lines()))

    def test_a_torn_note_at_a_segments_tail_is_set_aside(self):
        segment = next(self.project.joinpath('.interviews', self.iid).glob('*.jsonl'))
        good = segment.read_bytes()
        segment.write_bytes(good + b'{"kind":"note","points":{"Morning hand-over":')
        self.assertEqual(['question', 'answer'], [line['kind'] for line in self.lines()])
        self.assertEqual(good, segment.read_bytes())

    def test_append_refuses_a_line_its_own_reader_would_refuse_before_writing_a_byte(self):
        segment = next(self.project.joinpath('.interviews', self.iid).glob('*.jsonl'))
        good = segment.read_bytes()
        bad = {'schema_version': 1, 'sequence': 3, 'operation_id': 'k-bad', 'kind': 'note', 'author': CORA,
               'created_at': '2026-12-16T10:00:00Z', 'points': {'Morning hand-over': {'status': 'done', 'note': ''}}}
        with self.assertRaises(ValueError):
            interview_store._append(self.project, self.iid, bad, interview_store._limits(None))
        self.assertEqual(good, segment.read_bytes())


class WriteSideLimitTests(StoreCase):
    """C5: each new kind is checked with the design's limits on WRITE (design table "The
    interviewer's posts"): an ack 200, a note one line of 300 per point and one per answer, a
    summary 4,000 with at most 4 per interview and 20 drafts of 600, all plain text."""

    def test_ack_limits_and_order(self):
        self.refused(422, 'too_long', interview_store.post_ack, 'x' * 201, 'k-1', CORA)
        self.refused(422, 'reserved_text', interview_store.post_ack, 'Kind: task-checkpoint-v1\n{}', 'k-1', CORA)
        self.refused(422, 'invalid', interview_store.post_ack, 'Fine', 'k-1', dict(CORA, role='guest'))
        interview_store.post_ack(self.project, self.iid, 'x' * 200, 'k-1', CORA)
        self.refused(409, 'ack_limit', interview_store.post_ack, 'Again', 'k-2', CORA)
        interview_store.post_question(self.project, self.iid, 'Next?', 'q-2', CORA)
        self.refused(409, 'after_question', interview_store.post_ack, 'Hm', 'k-3', CORA)

    def test_an_ack_needs_a_guest_answer(self):
        other = interview_store.create(self.project, CORA, 'Second', 'Hello.')['id']
        with self.assertRaises(Refusal) as caught:
            interview_store.post_ack(self.project, other, 'Thanks', 'k-1', CORA)
        self.assertEqual('no_answer', caught.exception.code)

    def test_note_limits_and_one_per_answer(self):
        self.refused(422, 'invalid', interview_store.post_note, self.note(point='Not a point'), 'k-1', CORA)
        self.refused(422, 'invalid', interview_store.post_note, self.note(status='done'), 'k-1', CORA)
        self.refused(422, 'too_long', interview_store.post_note, self.note(note='x' * 301), 'k-1', CORA)
        self.refused(422, 'invalid', interview_store.post_note, self.note(note='one\ntwo'), 'k-1', CORA)
        self.refused(422, 'invalid', interview_store.post_note, {}, 'k-1', CORA)
        self.refused(422, 'invalid', interview_store.post_note,
                     {'Morning hand-over': {'status': 'open'}}, 'k-1', CORA)
        interview_store.post_note(self.project, self.iid, self.note(note=''), 'k-1', CORA)
        self.refused(409, 'note_limit', interview_store.post_note, self.note(), 'k-2', CORA)

    def test_summary_limits_drafts_refused_whole_and_at_most_four(self):
        self.refused(422, 'too_long', interview_store.post_summary, 'x' * 4001, [], 'k-1', CORA)
        self.refused(422, 'too_many', interview_store.post_summary, 'S', [DRAFT] * 21, 'k-1', CORA)
        for bad in (dict(DRAFT, kind='wish'), dict(DRAFT, title=''), dict(DRAFT, title='x' * 201),
                    dict(DRAFT, text='x' * 601), dict(DRAFT, text='Kind: task-checkpoint-v1\n{}'),
                    dict(DRAFT, point='Not a point'), dict(DRAFT, extra='x'), dict(DRAFT, title='a‮b')):
            before = self.lines()
            with self.assertRaises(Refusal, msg=bad):
                interview_store.post_summary(self.project, self.iid, 'S', [DRAFT, bad], 'k-1', CORA)
            self.assertEqual(before, self.lines())
        for number in range(1, 5):
            made = interview_store.post_summary(self.project, self.iid, 'Summary %d' % number, [DRAFT] * 20,
                                                'k-s%d' % number, CORA)
            self.assertEqual(number, made['revision'])
        self.refused(409, 'summary_limit', interview_store.post_summary, 'Fifth', [], 'k-s5', CORA)

    def test_a_closed_interview_takes_no_ack_note_summary_or_brief(self):
        interview_store.close(self.project, self.iid)
        self.refused(409, 'closed', interview_store.post_ack, 'Thanks', 'k-1', CORA)
        self.refused(409, 'closed', interview_store.post_note, self.note(), 'k-2', CORA)
        self.refused(409, 'closed', interview_store.post_summary, 'S', [], 'k-3', CORA)
        with self.assertRaises(Refusal) as caught:
            interview_store.set_brief(self.project, self.iid, 'New', POINTS)
        self.assertEqual('closed', caught.exception.code)

    def test_the_brief_checks_its_points(self):
        for bad in (['Same', 'Same'], ['x' * 201], ['a\nb'], ['ok'] * 21, 'Morning', [''], [3]):
            with self.assertRaises(Refusal, msg=bad):
                interview_store.set_brief(self.project, self.iid, 'Brief', bad)
        self.assertEqual(POINTS, interview_store.read_interview(self.project, self.iid)['points'])
        interview_store.set_brief(self.project, self.iid, '', [])
        self.assertEqual(('', []), tuple(interview_store.read_interview(self.project, self.iid)[k]
                                         for k in ('brief', 'points')))


class ReplayTests(StoreCase):
    def test_a_note_replay_compares_its_points(self):
        first = interview_store.post_note(self.project, self.iid, self.note(), 'k-note', CORA)
        again = interview_store.post_note(self.project, self.iid, self.note(), 'k-note', CORA)
        self.assertTrue(again['replayed'])
        self.assertEqual(first['sequence'], again['sequence'])
        self.refused(409, 'operation_reused', interview_store.post_note, self.note(status='open'), 'k-note', CORA)

    def test_a_summary_replay_compares_its_drafts_and_text(self):
        interview_store.post_summary(self.project, self.iid, 'S', [DRAFT], 'k-sum', CORA)
        self.assertTrue(interview_store.post_summary(self.project, self.iid, 'S', [DRAFT], 'k-sum', CORA)['replayed'])
        self.refused(409, 'operation_reused', interview_store.post_summary, 'S', [], 'k-sum', CORA)
        self.refused(409, 'operation_reused', interview_store.post_summary, 'T', [DRAFT], 'k-sum', CORA)

    def test_a_key_is_one_line_across_kinds(self):
        interview_store.post_ack(self.project, self.iid, 'Thanks', 'k-one', CORA)
        self.refused(409, 'operation_reused', interview_store.post_summary, 'Thanks', [], 'k-one', CORA)


class Posting:
    """Helpers for the member posts route over HTTP (a mixin of ``GuestCase``)."""

    def posts(self, made):
        return '/v1/projects/north/interviews/%s/posts' % made['interview']['id']

    def brief(self, made, body=None, token=None, key=None):
        return self.call('PUT', '/v1/projects/north/interviews/%s/brief' % made['interview']['id'],
                         body if body is not None else {'brief': 'Ask about the hand-over.', 'points': POINTS},
                         token if token is not None else self.cora, key=key)

    def answered(self):
        """An interview with a brief, a bound guest, a question and the guest's answer."""
        made = self.create()
        self.assertEqual(200, self.brief(made)[0])
        answer, cookie, _ = self.start(made)
        self.assertEqual(201, self.call('POST', self.posts(made), {'kind': 'question', 'text': 'What changes?'},
                                        self.cora, key='web-question-1')[0])
        status, body, _ = self.write(made, cookie.value, 'answer', {'text': 'The list.', 'operation_id': 'g-a1'},
                                     csrf=answer['csrf'])
        self.assertEqual(200, status, body)
        return made, answer, cookie


class PostsRouteTests(Posting, GuestCase):
    """The ONE posts route over HTTP: Q2's authority, the per-kind fields and the guest's view."""

    def test_q2_ack_note_and_summary_need_interviews_invite_and_the_reader_check(self):
        made, _answer, _cookie = self.answered()
        bodies = {'ack': {'kind': 'ack', 'text': 'Thanks.'},
                  'note': {'kind': 'note', 'points': {'Morning hand-over': {'status': 'covered', 'note': 'Done.'}}},
                  'summary': {'kind': 'summary', 'text': 'You want one list.', 'drafts': [DRAFT]}}
        for kind, body in bodies.items():
            for who in (self.vera, self.carl):
                status, answer = self.call('POST', self.posts(made), body, who, key='web-denied-' + kind)
                self.assertEqual(403, status, (kind, answer))
            self.assertEqual([], [line for line in self.lines(made) if line['kind'] == kind])
            status, answer = self.call('POST', self.posts(made), body, self.cora, key='web-posted-' + kind)
            self.assertEqual(201, status, (kind, answer))
            self.assertEqual(self.ids['cora'], answer['line']['author']['id'])
            self.assertEqual(200, self.call('POST', self.posts(made), body, self.cora, key='web-posted-' + kind)[0])
        self.assertEqual(['question', 'answer', 'ack', 'note', 'summary'], [l['kind'] for l in self.lines(made)])

    def test_q2_a_demoted_inviter_still_reads_but_posts_nothing(self):
        made, _answer, _cookie = self.answered()
        self.demote('cora')
        status, _ = self.call('GET', '/v1/projects/north/interviews/%s' % made['interview']['id'], None, self.cora)
        self.assertEqual(200, status, 'the inviter stays a reader of the interview they made')
        for kind, body in (('ack', {'kind': 'ack', 'text': 'Thanks.'}),
                           ('summary', {'kind': 'summary', 'text': 'S', 'drafts': []})):
            status, answer = self.call('POST', self.posts(made), body, self.cora, key='web-demoted-' + kind)
            self.assertEqual(403, status, (kind, answer))
        self.assertEqual(['question', 'answer'], [l['kind'] for l in self.lines(made)])

    def test_each_kind_takes_its_own_fields_only(self):
        made, _answer, _cookie = self.answered()
        for body in ({'kind': 'ack', 'text': 'Thanks.', 'points': {}},
                     {'kind': 'note', 'text': 'Covered.'},
                     {'kind': 'question', 'text': 'Q?', 'drafts': []},
                     {'kind': 'summary', 'text': 'S', 'drafts': [], 'revision': 2},
                     {'kind': 'item', 'text': 'x'}):
            status, answer = self.call('POST', self.posts(made), body, self.cora, key='web-fields')
            self.assertEqual(422, status, (body, answer))
        self.assertEqual(['question', 'answer'], [l['kind'] for l in self.lines(made)])
        status, answer = self.call('POST', self.posts(made), {'kind': 'summary', 'text': 'No drafts.'},
                                   self.cora, key='web-nodrafts')
        self.assertEqual(201, status, answer)
        self.assertEqual([], answer['line']['drafts'])

    def test_the_guest_sees_the_ack_and_the_summary_text_never_a_note_or_a_draft(self):
        made, _answer, cookie = self.answered()
        for key, body in (('web-guest-ack', {'kind': 'ack', 'text': 'Thanks.'}),
                          ('web-guest-note', {'kind': 'note', 'points': {'Morning hand-over':
                                                                   {'status': 'covered', 'note': 'Secret.'}}}),
                          ('web-guest-summary', {'kind': 'summary', 'text': 'You want one list.', 'drafts': [DRAFT]})):
            self.assertEqual(201, self.call('POST', self.posts(made), body, self.cora, key=key)[0])
        status, me, _headers = self.me(made, cookie.value)
        self.assertEqual(200, status, me)
        self.assertEqual(['question', 'answer', 'ack', 'summary'], [line['kind'] for line in me['messages']])
        self.assertEqual('You want one list.', me['messages'][-1]['text'])
        shown = json.dumps(me)
        for hidden in ('Secret.', 'Hand-over list', 'drafts', 'points'):
            self.assertNotIn(hidden, shown)

    def test_the_brief_route(self):
        made = self.create()
        for who in (self.vera, self.carl):
            self.assertEqual(403, self.brief(made, token=who)[0])
        status, answer = self.brief(made)
        self.assertEqual(200, status, answer)
        answer.pop('server_time', None)
        self.assertEqual({'brief': 'Ask about the hand-over.', 'points': POINTS,
                          'warning': ('The person you invite may see this. The assistant uses it to ask '
                                      'questions and can be asked about it.')}, answer)
        self.assertEqual(POINTS, self.folder_record(made)['points'])
        self.assertEqual(422, self.brief(made, {'brief': 'B', 'points': ['a', 'a']})[0])
        self.assertEqual(422, self.brief(made, {'brief': 'B'})[0])
        self.assertEqual(422, self.brief(made, {'brief': 'B', 'points': [], 'intro': 'x'})[0])
        self.backend.interview_links_enabled = False
        self.assertEqual(403, self.brief(made, {'brief': 'Off', 'points': []})[0])
        self.backend.interview_links_enabled = True
        self.start(made)
        self.act('not-them', made)
        self.assertEqual(409, self.brief(made, {'brief': 'Closed', 'points': []})[0])
        self.assertEqual(POINTS, self.folder_record(made)['points'])

    def test_the_switch_off_refuses_every_kind(self):
        made, _answer, _cookie = self.answered()
        self.backend.interview_links_enabled = False
        status, _ = self.call('POST', self.posts(made), {'kind': 'ack', 'text': 'Thanks.'}, self.cora, key='web-switch-off')
        self.assertEqual(403, status)
        self.assertEqual(['question', 'answer'], [l['kind'] for l in self.lines(made)])


class RevokeRaceTests(Posting, GuestCase):
    """C3: a revoke or a "Not them" that lands after the route's first check and before its write.
    The hook runs it as the route takes the interview's outer lock: after the first ``store.lock``
    check, before the second. The post refuses with S1's 409 and appends no line."""

    BODIES = {'ack': {'kind': 'ack', 'text': 'Thanks.'},
              'note': {'kind': 'note', 'points': {'Morning hand-over': {'status': 'covered', 'note': 'Done.'}}},
              'summary': {'kind': 'summary', 'text': 'You want one list.', 'drafts': [DRAFT]}}

    def raced(self, made, kind, action):
        real = interview_links.interview_lock
        fired = []

        def hooked(folder, interview_id):
            if not fired:
                fired.append(action)
                self.act(action, made)
            return real(folder, interview_id)

        before = self.lines(made)
        with patch.object(interview_links, 'interview_lock', side_effect=hooked):
            status, answer = self.call('POST', self.posts(made), self.BODIES[kind], self.cora,
                                       key='web-race-%s-%s' % (kind, action))
        self.assertEqual([action], fired)
        self.assertEqual((409, 'conflict'), (status, answer.get('error', {}).get('code', answer.get('code'))),
                         (kind, action, answer))
        self.assertEqual(before, self.lines(made), (kind, action))
        return answer

    def test_a_revoke_between_the_check_and_the_write_appends_nothing(self):
        for kind in self.BODIES:
            with self.subTest(kind=kind):
                made, _answer, _cookie = self.answered()
                answer = self.raced(made, kind, 'revoke')
                self.assertIn('no live link', json.dumps(answer))

    def test_a_not_them_between_the_check_and_the_write_appends_nothing(self):
        for kind in self.BODIES:
            with self.subTest(kind=kind):
                made, _answer, _cookie = self.answered()
                answer = self.raced(made, kind, 'not-them')
                self.assertIn('closed for good', json.dumps(answer))

    def test_control_without_the_race_each_kind_is_written(self):
        made, _answer, _cookie = self.answered()
        for kind, body in self.BODIES.items():
            self.assertEqual(201, self.call('POST', self.posts(made), body, self.cora, key='web-control-' + kind)[0])

    def test_after_a_revoke_nothing_is_posted_until_the_link_is_reissued(self):
        made, _answer, _cookie = self.answered()
        self.act('revoke', made)
        status, _ = self.call('POST', self.posts(made), self.BODIES['ack'], self.cora, key='web-after-revoke')
        self.assertEqual(409, status)
        self.assertEqual(['question', 'answer'], [l['kind'] for l in self.lines(made)])
        self.act('reissue', made, expect=201)
        status, answer = self.call('POST', self.posts(made), self.BODIES['ack'], self.cora, key='web-after-reissue')
        self.assertEqual(201, status, answer)


if __name__ == '__main__':
    unittest.main()
