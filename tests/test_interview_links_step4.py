"""Tests for the interview notices, traffic budgets and stopped-state recovery."""
import copy
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_KIT = Path(__file__).resolve().parents[1]
for _entry in (str(_KIT), str(_KIT / 'tests')):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import admin
from http_auth import now_iso
import interview_links
import interview_store
import record_json
from test_interview_links_guest import GuestCase


class StepFourTests(GuestCase):
    def test_q4_consenting_owner_reads_only_their_interview(self):
        chosen = self.create()
        other = self.create(label='Other interview')
        with self.store.lock:
            self.record(chosen)['consenting_owner'] = self.ids['carl']
        chosen_path = '/v1/projects/north/interviews/' + chosen['interview']['id']
        other_path = '/v1/projects/north/interviews/' + other['interview']['id']

        self.assertEqual(200, self.call('GET', chosen_path, token=self.carl)[0])
        self.assertEqual(403, self.call('GET', other_path, token=self.carl)[0])
        self.assertEqual(403, self.call('GET', chosen_path, token=self.vera)[0])
        self.assertIn(self.call('GET', chosen_path, token=self.nora)[0], (403, 404))

    def test_q4_consenting_owner_keeps_the_same_read_gate_for_ended_links(self):
        for state in ('revoked', 'finished'):
            with self.subTest(state=state):
                made = self.create(label='Ended interview ' + state, check_code=False)
                self.start(made)
                with self.store.lock:
                    self.record(made)['consenting_owner'] = self.ids['carl']
                if state == 'revoked':
                    self.act('revoke', made)
                else:
                    self.finish_link(made)
                path = '/v1/projects/north/interviews/' + made['interview']['id']
                self.assertEqual(200, self.call('GET', path, token=self.carl)[0])
                self.assertEqual(403, self.call('GET', path, token=self.vera)[0])
                self.assertEqual(403, self.call('POST', path + '/posts', {'kind': 'question', 'text': 'A question?'},
                                                self.carl, key='ended-reader-post')[0])

    def test_q4_the_reader_uses_user_id_instead_of_a_bound_keys_actor_label(self):
        made = self.create()
        record = self.record(made)
        record['consenting_owner'] = self.ids['carl']
        interview = interview_store.read_interview(self.files_root / 'north', made['interview']['id'])
        carl = self.service.authenticate(self.carl)
        vera = self.service.authenticate(self.vera)
        # Native bound keys supply actor labels. The HTTP reader uses the account of the live person session.
        carl.actor = self.ids['vera']
        vera.actor = self.ids['carl']
        self.assertTrue(interview_links.can_read_interview(self.service, carl, 'north', interview, [record]))
        self.assertFalse(interview_links.can_read_interview(self.service, vera, 'north', interview, [record]))
        self.assertFalse(interview_links.can_read_interview(
            self.service, vera, 'north', dict(interview, consenting_owner=vera.user_id), [record]))

    def finish_link(self, made):
        """The saved part of the guest's summary confirmation that S1 reads."""
        with self.store.lock:
            record = self.record(made)
            record.update(state='finished', finished_at=now_iso(self.clock()),
                          confirmed_summary_sequence=1, confirmed_drafts_digest='0' * 64,
                          bound_session_hash=None, bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None)
            interview_links.check_record(record)
            self.store.save()

    def test_g12_a_finished_unconfirmed_link_can_be_confirmed_and_replayed_once(self):
        made = self.create(check_code=False)
        self.start(made)
        self.finish_link(made)
        key = 'confirm-finished-first'
        path = '/v1/projects/north/interviews/' + made['interview']['id']
        self.assertTrue(any(notice.get('needs_confirmation') for notice in
                            self.call('GET', path, token=self.cora)[1]['notices']))
        self.act('confirm-binding', made, token=self.cody, expect=403)
        _, confirmed = self.act('confirm-binding', made, key=key)
        at = confirmed['link']['binding_confirmed_at']
        self.assertEqual(('finished', self.ids['cora'], at, 'button'),
                         (confirmed['link']['state'], confirmed['link']['binding_confirmed_by'],
                          self.folder_record(made)['binding_confirmed_at'], self.folder_record(made)['binding_confirmed_how']))
        self.assertIsNotNone(at)
        self.assertEqual(at, self.act('confirm-binding', made, key=key)[1]['link']['binding_confirmed_at'])
        self.act('confirm-binding', made, expect=409)
        self.assertEqual(1, self.record(made)['confirmed_summary_sequence'])

    def test_g12_confirmation_before_finish_survives_the_saved_summary_and_refuses_a_second_confirmation(self):
        made = self.create(check_code=False)
        self.start(made)
        _, confirmed = self.act('confirm-binding', made)
        at = confirmed['link']['binding_confirmed_at']
        self.finish_link(made)
        self.act('confirm-binding', made, expect=409)
        self.assertEqual(at, self.record(made)['binding_confirmed_at'])
        self.assertEqual(at, self.folder_record(made)['binding_confirmed_at'])

    def test_g12_an_expired_link_never_gets_a_binding_confirmation(self):
        made = self.create(check_code=False)
        with self.store.lock:
            self.record(made)['state'] = 'expired'
        self.act('confirm-binding', made, expect=409)
        self.assertIsNone(self.folder_record(made)['binding_confirmed_at'])

    def test_miss_budget_is_soft_and_separate_from_member_sign_in(self):
        for _ in range(30):
            self.assertEqual(404, self.guest('POST', '/v1/interview/view', {'token': 'unknown'})[0])
        limited = self.guest('POST', '/v1/interview/view', {'token': 'unknown'})
        self.assertEqual(429, limited[0])
        self.assertEqual(['10'], limited[2]['retry-after'])
        self.assertEqual(404, self.guest('POST', '/v1/interview/view', {'token': 'unknown'},
                                        source='203.0.114.5')[0])
        self.session('cora', 'cora-password-1', source='203.0.113.5')
        self.clock.advance(10)
        self.assertEqual(404, self.guest('POST', '/v1/interview/view', {'token': 'unknown'})[0])
        self.assertEqual(429, self.guest('POST', '/v1/interview/view', {'token': 'unknown'})[0])

    def test_valid_view_is_paced_and_never_binds(self):
        made = self.create()
        original = copy.deepcopy(self.record(made))
        with self.counting() as writes:
            self.assertEqual(200, self.view(made)[0])
            limited = self.view(made)
            self.assertEqual(429, limited[0])
            self.assertEqual(['3'], limited[2]['retry-after'])
            self.clock.advance(3)
            self.assertEqual(200, self.view(made)[0])
        self.assertEqual([], writes)
        self.assertEqual(original, self.record(made))

    def test_installation_view_interval_uses_the_checked_setting(self):
        settings = {'interview_rate_limits': {'view_interval_seconds': 7}}
        self.backend.get_interview_rate_limits = lambda: admin.interview_rate_limits(self.tmp, doc=settings)
        made = self.create(check_code=False)
        self.assertEqual(200, self.view(made)[0])
        limited = self.view(made)
        self.assertEqual(429, limited[0])
        self.assertEqual(['7'], limited[2]['retry-after'])
        warnings = []
        settings['interview_rate_limits']['view_interval_seconds'] = False
        self.assertEqual({}, admin.interview_rate_limits(self.tmp, doc=settings, warnings=warnings))
        self.assertEqual(1, len(warnings))

    def test_a_day_old_pause_is_noticed_without_exposing_any_answer(self):
        made = self.create()
        answer, cookie, _ = self.start(made)
        self.assertEqual(200, self.write(made, cookie.value, 'pause', {'operation_id': 'op-pause-day'},
                                        csrf=answer['csrf'])[0])
        path = '/v1/projects/north/interviews/' + made['interview']['id']
        near = self.call('GET', path, token=self.cora)[1]
        self.assertNotIn('paused', [item['kind'] for item in near['notices']])
        self.clock.advance(86401)
        inviter = self.session('cora', 'cora-password-1')
        status, later = self.call('GET', path, token=inviter)
        self.assertEqual(200, status, later)
        self.assertIn('paused', [item['kind'] for item in later['notices']])

    def test_my_work_includes_suspended_notices_only_with_interview_storage(self):
        made = self.create(check_code=False)
        self.start(made)
        self.backend.interview_links_enabled = False
        status, work = self.call('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, status, work)
        self.assertEqual(['suspended'], [notice['kind'] for notice in work['interview_notices']])

        with patch.object(self.backend, 'files_project', None):
            status, work = self.call('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, status, work)
        self.assertEqual([], work['interview_notices'])

    def test_view_address_budget_counts_valid_views_without_spending_another_address_slot(self):
        made = self.create(check_code=False)
        for _ in range(60):
            self.assertEqual(200, self.view(made)[0])
            self.clock.advance(3)
        limited = self.view(made)
        self.assertEqual(429, limited[0])
        self.assertEqual(['3420'], limited[2]['retry-after'])
        self.assertEqual(200, self.view(made, source='203.0.114.5')[0])

    def test_answer_and_skip_share_a_write_budget_and_pause_counts_towards_the_cap(self):
        made = self.create(check_code=False)
        answer, cookie, _ = self.start(made)
        csrf = answer['csrf']
        self.question(made, 'First question?', 'op-question-one')
        body = {'text': 'The handover.', 'operation_id': 'op-answer-one'}
        self.assertEqual(200, self.write(made, cookie.value, 'answer', body, csrf=csrf)[0])
        self.question(made, 'Second question?', 'op-question-two')
        skip = {'operation_id': 'op-second-skip'}
        limited = self.write(made, cookie.value, 'skip', skip, csrf=csrf)
        self.assertEqual(429, limited[0])
        self.assertEqual(['2'], limited[2]['retry-after'])
        self.assertTrue(self.write(made, cookie.value, 'answer', body, csrf=csrf)[1]['replayed'])
        with patch.object(interview_links, 'GUEST_WRITE_LIMIT', 3):
            self.clock.advance(2)
            self.assertEqual(200, self.write(made, cookie.value, 'skip', skip, csrf=csrf)[0])
            self.clock.advance(2)
            self.assertEqual(200, self.write(made, cookie.value, 'pause', {'operation_id': 'op-pause'}, csrf=csrf)[0])
            self.question(made, 'Third question?', 'op-question-three')
            self.clock.advance(2)
            self.assertEqual(409, self.write(made, cookie.value, 'skip', {'operation_id': 'op-third-skip'}, csrf=csrf)[0])
        self.assertEqual(['question', 'answer', 'question', 'skip', 'pause', 'question'],
                         [line['kind'] for line in self.lines(made)])

    def test_guest_read_budget_belongs_to_the_session_and_saves_nothing(self):
        first = self.create()
        second = self.create(label='Other link')
        _, first_cookie, _ = self.start(first)
        _, second_cookie, _ = self.start(second)
        self.assertEqual(200, self.me(first, first_cookie.value)[0])
        self.assertEqual(200, self.me(second, second_cookie.value)[0])

        with self.counting() as writes:
            limited = self.me(first, first_cookie.value)
            self.assertEqual(429, limited[0])
            self.assertEqual(['3'], limited[2]['retry-after'])
            self.clock.advance(3)
            self.assertEqual(200, self.me(first, first_cookie.value)[0])
        self.assertEqual([], writes)

    def test_second_bind_notice_and_audit_are_coalesced_per_interview(self):
        made = self.create()
        self.start(made)
        with self.counting() as writes:
            for _ in range(4):
                answer = self.guest('POST', '/v1/interview/bind', self.bind_body(made))
                self.assertRefused(answer, 409, 'link_used')
        self.assertEqual([1], writes)
        events = self.audit('interviews.bind_refused')
        self.assertEqual(1, len(events))
        self.assertNotIn(made['token'], json.dumps(events))
        self.assertNotIn(made['check_code'], json.dumps(events))

        path = '/v1/projects/north/interviews/' + made['interview']['id']
        status, answer = self.call('GET', path, token=self.cora)
        self.assertEqual(200, status, answer)
        refused = [notice for notice in answer['notices'] if notice['kind'] == 'refused_bind']
        self.assertEqual([4], [notice['count'] for notice in refused])
        self.assertEqual(403, self.call('GET', path, token=self.vera)[0])

    def test_a1_coalesces_a_thousand_guest_events_and_saves_once_per_hour(self):
        made = self.create()
        self.start(made)
        record = self.record(made)
        with self.counting() as writes, self.store.lock:
            for kind in ('bind_refused', 'wrong_code'):
                for _ in range(1000):
                    interview_links._guest_audit(self.service, record, kind, 'test-request', persist=True)
            self.assertEqual([1, 1], writes)
            self.clock.advance(3600)
            for kind in ('bind_refused', 'wrong_code'):
                interview_links._guest_audit(self.service, record, kind, 'test-request', persist=True)
        self.assertEqual([1, 1, 1, 1], writes)
        for kind in ('bind_refused', 'wrong_code'):
            events = self.audit('interviews.' + kind)
            self.assertEqual(2, len(events))
            self.assertEqual([999, 0], [event['repeats_omitted'] for event in events])
            self.assertNotIn(made['token'], json.dumps(events))
            self.assertNotIn(made['check_code'], json.dumps(events))

    def test_restore_ends_unfinished_links_and_clears_guest_material(self):
        pending = self.create()
        bound = self.create(label='Bound interview')
        self.start(bound)
        document = copy.deepcopy(self.service.state)
        original = {key: copy.deepcopy(document[key]) for key in ('users', 'credentials', 'sessions')}

        result = interview_links.revoke_unfinished(document, now=self.clock())
        self.assertEqual({pending['link']['id'], bound['link']['id']}, set(result['links']))
        for record in document['interview_links'].values():
            self.assertEqual(('revoked', '(restore)'), (record['state'], record['revoked_by']))
            self.assertIsNone(record['bound_session_hash'])
            self.assertIsNone(record['bound_csrf'])
            self.assertIsNone(record['bind_nonce_hash'])
        self.assertEqual(original, {key: document[key] for key in original})

    def test_restore_sweeps_interview_credentials_by_type_and_keeps_other_scopes(self):
        made = self.create()
        finished = self.create(label='Completed interview')
        self.start(finished)
        record = self.record(finished)
        record.update(state='finished', finished_at=record['bound_at'], bound_session_hash=None,
                      bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None,
                      confirmed_summary_sequence=1, confirmed_drafts_digest='0' * 64)
        assigned, orphan, retained, rooms = ['cred_%016x' % n for n in range(1, 5)]
        self.record(made)['interviewer_credential_id'] = assigned
        record['interviewer_credential_id'] = retained
        document = copy.deepcopy(self.service.state)
        document['fenced_credentials'] = {
            assigned: {'scopes': ['interview'], 'interview_id': made['interview']['id'], 'revoked': False},
            orphan: {'scopes': ['interview'], 'interview_id': finished['interview']['id'], 'revoked': False},
            retained: {'scopes': ['interview'], 'interview_id': finished['interview']['id'], 'revoked': False},
            rooms: {'scopes': ['rooms'], 'interview_id': None, 'revoked': False},
        }
        kept = copy.deepcopy(document)
        changes = interview_links.revoke_unfinished(kept, now=self.clock())
        # g-should3-fenced-cred: every unrevoked interview-scoped fenced credential is revoked fail-closed,
        # even when paired with a finished link; other scopes (rooms) stay unrevoked under --credentials keep.
        self.assertEqual({assigned, orphan, retained}, set(changes['credentials']))
        self.assertTrue(kept['fenced_credentials'][assigned]['revoked'])
        self.assertTrue(kept['fenced_credentials'][orphan]['revoked'])
        self.assertTrue(kept['fenced_credentials'][retained]['revoked'])
        self.assertFalse(kept['fenced_credentials'][rooms]['revoked'])
        changes = interview_links.revoke_unfinished(document, now=self.clock(), revoke_credentials=True)
        self.assertEqual({assigned, orphan, retained, rooms}, set(changes['credentials']))

    def test_g_should3_restore_revokes_unrevoked_interview_fenced_credential_on_finished_link(self):
        finished = self.create(label='Finished cred sweep', check_code=False)
        self.start(finished)
        self.finish_link(finished)
        cred_id = 'cred_' + '9' * 16
        rooms_id = 'cred_' + '8' * 16
        with self.store.lock:
            self.record(finished)['interviewer_credential_id'] = cred_id
        document = copy.deepcopy(self.service.state)
        document['fenced_credentials'] = {
            cred_id: {'scopes': ['interview'], 'interview_id': finished['interview']['id'], 'revoked': False},
            rooms_id: {'scopes': ['rooms'], 'interview_id': None, 'revoked': False},
        }
        result = interview_links.revoke_unfinished(document, now=self.clock(), revoke_credentials=False)
        self.assertEqual([cred_id], result['credentials'])
        self.assertIs(document['fenced_credentials'][cred_id]['revoked'], True)
        self.assertIs(document['fenced_credentials'][rooms_id]['revoked'], False)

    def test_rollback_cleans_flagged_agents_only_and_clears_grants_on_reupgrade(self):
        flagged, ordinary = 'agent_' + '1' * 16, 'agent_' + '2' * 16
        stray, regular = 'cred_' + '1' * 16, 'cred_' + '2' * 16
        document = {'agents': {flagged: {'interviews': True, 'enabled': True, 'projects': ['north']},
                               ordinary: {'enabled': True, 'projects': ['south']}},
                    'credentials': {stray: {'agent_id': flagged}, regular: {'agent_id': ordinary}},
                    'coordinator_grants': {'north': {flagged: {}, ordinary: {}}},
                    'release_grants': {'south': {flagged: {}}}}
        downgraded = copy.deepcopy(document)
        changes = interview_links.prepare_downgrade(downgraded)
        self.assertEqual([stray], changes['credentials'])
        self.assertEqual([flagged], changes['agents'])
        self.assertFalse(downgraded['agents'][flagged]['enabled'])
        self.assertEqual(['north'], downgraded['agents'][flagged]['projects'])
        changes = interview_links.revoke_unfinished(document, now=self.clock(), reason=interview_links.ROLLBACK)
        self.assertEqual([stray], changes['credentials'])
        self.assertEqual([], document['agents'][flagged]['projects'])
        self.assertTrue(document['agents'][ordinary]['enabled'])
        self.assertFalse(document['credentials'][regular].get('revoked', False))
        self.assertEqual({'north': {ordinary: {}}}, document['coordinator_grants'])
        self.assertEqual({}, document['release_grants'])

    def test_pruning_caps_ended_records_and_preserves_an_unfinished_receipt(self):
        old = self.create(label='Old link')
        self.act('revoke', old)
        receipt = self.create(label='Incomplete receipt')
        self.start(receipt)
        record = self.record(receipt)
        record.update(state='finished', finished_at=record['bound_at'], bound_session_hash=None,
                      bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None)
        self.record(old)['revoked_at'] = now_iso(self.clock() - 91 * 86400)
        self.create(label='Triggers link retention')
        self.assertNotIn(old['link']['id'], {row['id'] for row in self.service.state['interview_links'].values()})
        self.assertEqual('finished', self.record(receipt)['state'])

    def test_restore_web_state_reports_link_and_notifies_the_inviter_after_reload(self):
        made = self.create()
        self.start(made)
        directory = self.tmp / 'backups'
        directory.mkdir()
        (directory / admin.HTTP_STATE_JSON).write_bytes(self.state_path.read_bytes())
        with patch.object(admin, 'http_service_processes', return_value=[]):
            result = admin.restore_http_state(self.tmp, named=str(self.state_path), now=self.clock())
        self.assertIn(made['link']['id'], result)
        restored = record_json.loads(self.state_path.read_text(encoding='utf-8'))
        record = next(iter(restored['interview_links'].values()))
        self.assertIsNone(record['bound_csrf'])
        self.assertEqual('(restore)', record['revoked_by'])
        with self.store.lock:
            self.service.state['interview_links'] = restored['interview_links']
        self.assertEqual(401, self.call('GET', '/v1/me/work', token=self.cora)[0])
        self.cora = self.session('cora', 'cora-password-1')
        self.cody = self.session('cody', 'cody-password-1')
        status, work = self.call('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, status, work)
        self.assertEqual(['restore'], [notice['kind'] for notice in work['interview_notices']])
        self.assertNotIn(made['token'], json.dumps(work))
        self.assertEqual([], self.call('GET', '/v1/me/work', token=self.cody)[1]['interview_notices'])

    def test_f_should6_my_work_notices_clear_after_action_confirmation_or_session_expiry(self):
        # 1. Five wrong codes -> notice appears -> re-issue -> notice clears.
        wrong = self.create(label='Wrong code desk')
        for step in range(5):
            bad = str((int(wrong['check_code']) + step + 1) % 1000000).zfill(6)
            self.guest('POST', '/v1/interview/bind', self.bind_body(wrong, code=bad))
        notices = self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices']
        self.assertEqual(['check_code'], [n['kind'] for n in notices])
        self.act('reissue', wrong, expect=201)
        self.assertEqual([], self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices'])

        # 2. Not-them -> notice appears -> start-again -> notice clears from My work and detail.
        nt = self.create(label='Not them notice desk', check_code=False)
        self.start(nt)
        self.act('not-them', nt)
        notices = self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices']
        self.assertEqual(['not_them'], [n['kind'] for n in notices])
        self.assertEqual(201, self.call('POST', '/v1/projects/north/interviews/%s/start-again'
                                        % nt['interview']['id'], {}, token=self.cora)[0])
        self.assertEqual([], self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices'])
        self.assertEqual([], self.call('GET', '/v1/projects/north/interviews/' + nt['interview']['id'],
                                       token=self.cora)[1]['notices'])

        # 3. Unconfirmed bound link -> notice appears -> confirm-binding -> 'bound' notice clears.
        bound = self.create(label='Confirm notice desk', check_code=False)
        self.start(bound)
        notices = self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices']
        self.assertEqual(['bound'], [n['kind'] for n in notices])
        self.act('confirm-binding', bound)
        self.assertEqual([], self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices'])

        # 4. Expired link -> notice appears -> re-issue -> notice clears.
        exp = self.create(label='Expired notice desk', check_code=False, ttl_hours=1)
        self.clock.advance(3601)
        self.cora = self.session('cora', 'cora-password-1')
        notices = self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices']
        self.assertEqual(['expired'], [n['kind'] for n in notices])
        self.act('reissue', exp, expect=201)
        self.assertEqual([], self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices'])

        # 5. Bound link past its 7-day absolute life leaves My work and open count.
        aged = self.create(label='Aged bound desk', check_code=False)
        self.start(aged)
        with self.store.lock:
            self.assertGreaterEqual(interview_links._open_count(self.service, 'north', self.service._expiry_now()), 1)
        self.clock.advance(8 * 86400)
        self.cora = self.session('cora', 'cora-password-1')
        work_after = self.call('GET', '/v1/me/work', token=self.cora)[1]['interview_notices']
        self.assertEqual([], [n for n in work_after if n['link_id'] == aged['link']['id']])
        with self.store.lock:
            self.assertEqual(0, interview_links._open_count(self.service, 'north', self.service._expiry_now()))

    @unittest.skipUnless(os.name == 'posix', 'The stopped-office lock needs POSIX fcntl')
    def test_rollback_commands_hold_stopped_office_guard_and_report_revocations(self):
        made = self.create()
        self.start(made)
        before = self.state_path.read_bytes()
        with patch.object(admin, 'http_service_processes', return_value=[1234]):
            with self.assertRaisesRegex(ValueError, 'Stop the service first'):
                admin.interview_link_maintenance(self.tmp, str(self.state_path), 'prepare-downgrade')
        self.assertEqual(before, self.state_path.read_bytes())

        with patch.object(admin, 'http_service_processes', return_value=[]):
            prepared = admin.interview_link_maintenance(self.tmp, str(self.state_path), 'prepare-downgrade')
            self.assertEqual([], prepared['links'])
            self.assertEqual(before, self.state_path.read_bytes())
            result = admin.interview_link_maintenance(self.tmp, str(self.state_path), 'revoke-unfinished',
                                                      reason='upgrade after rollback', now=self.clock())
        self.assertEqual([made['link']['id']], result['links'])
        record = next(iter(record_json.loads(self.state_path.read_text(encoding='utf-8'))['interview_links'].values()))
        self.assertIsNone(record['bound_session_hash'])
        self.assertEqual('(upgrade after rollback)', record['revoked_by'])
        self.assertEqual(0o600, self.state_path.stat().st_mode & 0o777)

    def test_m5_restore_leaves_ended_links_unchanged_and_keeps_closed_notice_priority(self):
        not_them = self.create(label='Not them desk', check_code=False)
        self.start(not_them)
        self.act('not-them', not_them)

        wrong_code = self.create(label='Five misses desk')
        for step in range(5):
            wrong = str((int(wrong_code['check_code']) + step + 1) % 1000000).zfill(6)
            self.guest('POST', '/v1/interview/bind', self.bind_body(wrong_code, code=wrong))
        self.assertEqual('(check code)', self.record(wrong_code)['revoked_by'])

        user_revoked = self.create(label='Manual revoke desk', check_code=False)
        self.act('revoke', user_revoked)

        expired_pending = self.create(label='Expired pending desk', check_code=False, ttl_hours=1)
        expired_explicit = self.create(label='Expired state desk', check_code=False)
        with self.store.lock:
            self.record(expired_explicit)['state'] = 'expired'
            self.store.save()

        self.clock.advance(3601)
        self.cora = self.session('cora', 'cora-password-1')
        live_pending = self.create(label='Live pending desk', check_code=False)
        live_bound = self.create(label='Live bound desk', check_code=False)
        self.start(live_bound)

        document = copy.deepcopy(self.service.state)
        before = {
            name: copy.deepcopy(document['interview_links'][self.digest(item)])
            for name, item in (('not_them', not_them), ('wrong_code', wrong_code),
                               ('user_revoked', user_revoked), ('expired_pending', expired_pending),
                               ('expired_explicit', expired_explicit))
        }
        result = interview_links.revoke_unfinished(document, now=self.clock())
        self.assertEqual({live_pending['link']['id'], live_bound['link']['id']}, set(result['links']))
        for name, item in (('not_them', not_them), ('wrong_code', wrong_code),
                           ('user_revoked', user_revoked), ('expired_pending', expired_pending),
                           ('expired_explicit', expired_explicit)):
            self.assertEqual(before[name], document['interview_links'][self.digest(item)], name)
        # Running rollback revoke-unfinished after restore does not overwrite (restore) either.
        later = copy.deepcopy(document)
        live_restored_before = copy.deepcopy(later['interview_links'][self.digest(live_bound)])
        rollback_result = interview_links.revoke_unfinished(later, now=self.clock() + 3600,
                                                            reason=interview_links.ROLLBACK)
        self.assertEqual([], rollback_result['links'])
        self.assertEqual(live_restored_before, later['interview_links'][self.digest(live_bound)])

        # Notices preserve not_them, check_code, expired; and closed interview takes priority over RESTORE.
        with self.store.lock:
            self.service.state['interview_links'] = document['interview_links']
        nt_notices = self.call('GET', '/v1/projects/north/interviews/' + not_them['interview']['id'],
                               token=self.cora)[1]['notices']
        self.assertEqual(['not_them'], [n['kind'] for n in nt_notices])
        wc_notices = self.call('GET', '/v1/projects/north/interviews/' + wrong_code['interview']['id'],
                               token=self.cora)[1]['notices']
        self.assertEqual(['check_code'], [n['kind'] for n in wc_notices])
        ex_notices = self.call('GET', '/v1/projects/north/interviews/' + expired_pending['interview']['id'],
                               token=self.cora)[1]['notices']
        self.assertEqual(['expired'], [n['kind'] for n in ex_notices])

        # Even if a closed interview's record carried RESTORE as revoked_by, closed interview wins.
        forced = copy.deepcopy(self.record(not_them))
        forced['revoked_by'] = interview_links.RESTORE
        closed_iv = self.folder_record(not_them)
        self.assertEqual(['not_them'],
                         [n['kind'] for n in interview_links._notices(self.service, forced, True, closed_iv)])

        # A non-finished revoked link that still holds a stray session hash is cleared by restore.
        stray_doc = copy.deepcopy(document)
        stray_rec = stray_doc['interview_links'][self.digest(user_revoked)]
        stray_rec['bound_session_hash'] = 'a' * 64
        stray_res = interview_links.revoke_unfinished(stray_doc, now=self.clock())
        self.assertEqual([user_revoked['link']['id']], stray_res['links'])
        self.assertIsNone(stray_rec['bound_session_hash'])

    def test_f_should1_raised_hash_floor_keeps_coded_links_readable_and_restorable(self):
        import http_auth
        pending = self.create(label='Floor pending')
        bound = self.create(label='Floor bound')
        _answer, morsel, _headers = self.start(bound)
        backup_bytes = self.state_path.read_bytes()
        with patch.object(http_auth, 'SCRYPT_N', http_auth.SCRYPT_N * 2):
            # Issue time still enforces the raised floor.
            with self.assertRaises(http_auth.HttpError):
                interview_links.new_record(
                    self.service, project='north', inviter=self.ids['cora'], inviter_name='Cora Lee',
                    label='Low floor', interview_id=pending['interview']['id'],
                    check_code_hash='scrypt$1$1$1$' + 'a' * 32 + '$' + 'b' * 64)
            # Existing check-code links remain readable, viewable, usable, and restorable.
            self.assertEqual(200, self.view(pending)[0])
            self.assertEqual(200, self.me(bound, morsel.value)[0])
            directory = self.tmp / 'backups'
            directory.mkdir(exist_ok=True)
            (directory / admin.HTTP_STATE_JSON).write_bytes(backup_bytes)
            with patch.object(admin, 'http_service_processes', return_value=[]):
                restored_text = admin.restore_http_state(self.tmp, named=str(self.state_path), now=self.clock())
                self.assertIn(bound['link']['id'], restored_text)
                self.assertIn(pending['link']['id'], restored_text)
                # Both rollback commands also succeed on the pre-restore state under the raised floor.
                doc_prep = record_json.loads(backup_bytes.decode('utf-8'))
                self.assertEqual([], interview_links.prepare_downgrade(doc_prep)['links'])
                doc_rev = record_json.loads(backup_bytes.decode('utf-8'))
                self.assertEqual({pending['link']['id'], bound['link']['id']},
                                 set(interview_links.revoke_unfinished(doc_rev, now=self.clock(),
                                                                       reason=interview_links.ROLLBACK)['links']))
                if os.name == 'posix':
                    self.state_path.write_bytes(backup_bytes)
                    prepared = admin.interview_link_maintenance(self.tmp, str(self.state_path), 'prepare-downgrade')
                    self.assertEqual([], prepared['links'])
                    revoked = admin.interview_link_maintenance(self.tmp, str(self.state_path), 'revoke-unfinished',
                                                               reason='upgrade after rollback', now=self.clock())
                    self.assertEqual({pending['link']['id'], bound['link']['id']}, set(revoked['links']))

    def test_f_should1_unreadable_link_record_is_quarantined_and_never_blocks_restore_or_rollback(self):
        bound = self.create(label='Healthy bound', check_code=False)
        self.start(bound)
        bad_key = 'deadbeef' * 8
        with self.store.lock:
            self.service.state['interview_links'][bad_key] = {'broken': True}
            self.store.save()
        broken_bytes = self.state_path.read_bytes()
        directory = self.tmp / 'backups'
        directory.mkdir(exist_ok=True)
        (directory / admin.HTTP_STATE_JSON).write_bytes(broken_bytes)
        with patch.object(admin, 'http_service_processes', return_value=[]):
            report = admin.restore_http_state(self.tmp, named=str(self.state_path), now=self.clock())
            self.assertIn(bound['link']['id'], report)
            self.assertIn(bad_key[:12], report)
            restored = record_json.loads(self.state_path.read_text(encoding='utf-8'))
            self.assertNotIn(bad_key, restored['interview_links'])
            self.assertEqual('(restore)', restored['interview_links'][self.digest(bound)]['revoked_by'])

            doc_prep = record_json.loads(broken_bytes.decode('utf-8'))
            prep_res = interview_links.prepare_downgrade(doc_prep, now=self.clock())
            self.assertTrue(any(bad_key[:12] in item['key'] for item in prep_res['quarantined']), prep_res)
            self.assertNotIn(bad_key, doc_prep['interview_links'])

            doc_roll = record_json.loads(broken_bytes.decode('utf-8'))
            roll_res = interview_links.revoke_unfinished(doc_roll, now=self.clock(),
                                                         reason=interview_links.ROLLBACK)
            self.assertEqual([bound['link']['id']], roll_res['links'])
            self.assertTrue(any(bad_key[:12] in item['key'] for item in roll_res['quarantined']), roll_res)
            self.assertNotIn(bad_key, doc_roll['interview_links'])

            if os.name == 'posix':
                self.state_path.write_bytes(broken_bytes)
                prepared = admin.interview_link_maintenance(self.tmp, str(self.state_path), 'prepare-downgrade')
                self.assertTrue(any(bad_key[:12] in item['key'] for item in prepared['quarantined']), prepared)
                after_prep = record_json.loads(self.state_path.read_text(encoding='utf-8'))
                self.assertNotIn(bad_key, after_prep['interview_links'])

                self.state_path.write_bytes(broken_bytes)
                rolled = admin.interview_link_maintenance(self.tmp, str(self.state_path), 'revoke-unfinished',
                                                          reason='upgrade after rollback', now=self.clock())
                self.assertEqual([bound['link']['id']], rolled['links'])
                self.assertTrue(any(bad_key[:12] in item['key'] for item in rolled['quarantined']), rolled)
                after_roll = record_json.loads(self.state_path.read_text(encoding='utf-8'))
                self.assertNotIn(bad_key, after_roll['interview_links'])
                self.assertIsNone(after_roll['interview_links'][self.digest(bound)]['bound_session_hash'])

    def digest(self, made):
        from http_auth import token_hash
        return token_hash(made['token'])


class RateAndRetention(GuestCase):
    """Fable SHOULD-3: forget pacing, 500-ended cap, incomplete-receipt sparing, rollback guards & audit."""

    def test_an_interrupted_forget_is_limited_for_one_minute_before_its_retry(self):
        made = self.create(label='Interrupted forget', check_code=False)
        answer, morsel, _headers = self.start(made)
        csrf = answer['csrf']
        # Simulate an interrupted forget where the folder pause fails after taking the forget slot.
        with patch.object(interview_store, 'guest_post',
                          side_effect=interview_store.Refusal(500, 'damaged', 'disk full')):
            status, _body, _hdrs = self.write(made, morsel.value, 'forget',
                                              {'operation_id': 'op-forget-fail'}, csrf=csrf)
            self.assertEqual(500, status)
        # Immediate retry within 60 seconds is rate-limited (kills M37 / forget-pace).
        limited = self.write(made, morsel.value, 'forget', {'operation_id': 'op-forget-retry'}, csrf=csrf)
        self.assertEqual(429, limited[0])
        self.assertEqual(['60'], limited[2]['retry-after'])
        self.clock.advance(60)
        ok = self.write(made, morsel.value, 'forget', {'operation_id': 'op-forget-retry'}, csrf=csrf)
        self.assertEqual(200, ok[0], ok[1])
        self.assertTrue(ok[1]['forgotten'])

    def test_the_prunable_cap_counts_ended_links_but_exempts_the_incomplete_receipt(self):
        from http_auth import token_hash
        incomplete = self.create(label='Incomplete old receipt', check_code=False)
        self.start(incomplete)
        complete_old = self.create(label='Complete old receipt', check_code=False)
        self.start(complete_old)
        old_iso = now_iso(self.clock() - 95 * 86400)
        with self.store.lock:
            inc_rec = self.record(incomplete)
            inc_rec.update(state='finished', finished_at=old_iso, bound_session_hash=None,
                           bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None,
                           confirmed_summary_sequence=1, confirmed_drafts_digest='0' * 64,
                           items_complete_at=None)
            interview_links.check_record(inc_rec)
            done_rec = self.record(complete_old)
            done_rec.update(state='finished', finished_at=old_iso, bound_session_hash=None,
                            bound_csrf=None, bind_nonce_hash=None, bind_nonce_until=None,
                            confirmed_summary_sequence=1, confirmed_drafts_digest='0' * 64,
                            items_complete_at=old_iso)
            interview_links.check_record(done_rec)
            # Plant 505 recent revoked links (within 90 days) so ONLY the 500 cap prunes the oldest 5 (kills M38).
            base_rec = copy.deepcopy(inc_rec)
            base_rec.update(state='revoked', finished_at=None, confirmed_summary_sequence=None,
                            confirmed_drafts_digest=None, items_complete_at=None,
                            revoked_by=self.ids['cora'])
            planted = []
            for idx in range(interview_links.ENDED_KEEP_LIMIT + 5):
                rec = copy.deepcopy(base_rec)
                rec['id'] = 'il-%012x' % (idx + 1)
                rec['revoked_at'] = now_iso(self.clock() - 1000 + idx)
                digest = token_hash('planted-token-%04d' % idx)
                self.service.state['interview_links'][digest] = rec
                planted.append((digest, rec['id']))
            self.store.save()
        # Trigger pruning via a fresh create.
        self.create(label='Prune trigger', check_code=False)
        kept = self.service.state['interview_links']
        # Incomplete receipt older than 90 days MUST be spared (kills M36).
        self.assertIn(token_hash(incomplete['token']), kept)
        # Complete receipt older than 90 days MUST be pruned.
        self.assertNotIn(token_hash(complete_old['token']), kept)
        # Of the 505 recent revoked links, exactly ENDED_KEEP_LIMIT (500) newest remain (kills M38).
        kept_planted = [digest for digest, _ in planted if digest in kept]
        self.assertEqual(interview_links.ENDED_KEEP_LIMIT, len(kept_planted))
        for old_digest, _ in planted[:5]:
            self.assertNotIn(old_digest, kept)

    def test_restore_and_rollback_revoke_credentials_in_document_and_audit_link_revocations(self):
        # Kills M18, M62, M65: assert actual credential mutation in document and interviews.revoked audit lines.
        made = self.create(label='Audit restore link', check_code=False)
        self.start(made)
        flagged = 'agent_' + 'a' * 16
        stray_cred = 'cred_' + 'a' * 16
        fenced_cred = 'cred_' + 'b' * 16
        rooms_cred = 'cred_' + 'c' * 16
        self.record(made)['interviewer_credential_id'] = fenced_cred
        document = copy.deepcopy(self.service.state)
        document['agents'][flagged] = {'interviews': True, 'enabled': True, 'projects': ['north']}
        document['credentials'][stray_cred] = {'agent_id': flagged, 'revoked': False}
        document['fenced_credentials'] = {
            fenced_cred: {'scopes': ['interview'], 'interview_id': made['interview']['id'], 'revoked': False},
            rooms_cred: {'scopes': ['rooms'], 'interview_id': None, 'revoked': False},
        }
        # M18: prepare_downgrade actually sets revoked=True on the flagged agent's ordinary credential.
        down_doc = copy.deepcopy(document)
        down_res = interview_links.prepare_downgrade(down_doc)
        self.assertEqual([stray_cred], down_res['credentials'])
        self.assertIs(down_doc['credentials'][stray_cred]['revoked'], True)
        # M62 + M65: restore actually sets revoked=True on fenced interview credential AND writes audit line.
        audit_before = len(document.get('audit', []))
        res = interview_links.revoke_unfinished(document, now=self.clock())
        self.assertEqual([made['link']['id']], res['links'])
        self.assertEqual([fenced_cred], res['credentials'])
        self.assertIs(document['fenced_credentials'][fenced_cred]['revoked'], True)
        self.assertIs(document['fenced_credentials'][rooms_cred]['revoked'], False)
        added = [ev for ev in document['audit'][audit_before:] if ev.get('action') == 'interviews.revoked']
        self.assertEqual(1, len(added))
        self.assertIn(made['link']['id'], added[0]['reason'])
        self.assertIn(interview_links.RESTORE, added[0]['reason'])
        # M18 on rollback revoke-unfinished too: ordinary credential revoked=True in document.
        roll_doc = copy.deepcopy(self.service.state)
        roll_doc['agents'][flagged] = {'interviews': True, 'enabled': True, 'projects': ['north']}
        roll_doc['credentials'][stray_cred] = {'agent_id': flagged, 'revoked': False}
        roll_res = interview_links.revoke_unfinished(roll_doc, now=self.clock(), reason=interview_links.ROLLBACK)
        self.assertIn(stray_cred, roll_res['credentials'])
        self.assertIs(roll_doc['credentials'][stray_cred]['revoked'], True)

    def test_rollback_revoke_unfinished_requires_exact_reason(self):
        # Kills M44: omitting or mistyping --reason refuses without modifying the state file.
        made = self.create(label='Reason guard', check_code=False)
        self.start(made)
        before = self.state_path.read_bytes()
        for bad_reason in (None, '', 'rollback', 'wrong reason'):
            with self.subTest(reason=bad_reason):
                with self.assertRaisesRegex(ValueError, 'upgrade after rollback'):
                    admin.interview_link_maintenance(self.tmp, str(self.state_path), 'revoke-unfinished',
                                                     reason=bad_reason)
        self.assertEqual(before, self.state_path.read_bytes())

    @unittest.skipUnless(os.name == 'posix', 'The stopped-office lock needs POSIX fcntl')
    def test_rollback_commands_refuse_when_office_lock_is_held(self):
        # Kills M43: an actually held office-service.lock refuses both rollback commands without writing.
        import fcntl
        made = self.create(label='Lock guard', check_code=False)
        self.start(made)
        before = self.state_path.read_bytes()
        lock_fd = os.open(str(self.tmp / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(admin, 'http_service_processes', return_value=[]):
                with self.assertRaises(ValueError) as prep_err:
                    admin.interview_link_maintenance(self.tmp, str(self.state_path), 'prepare-downgrade')
                self.assertIn('interview-links prepare-downgrade', str(prep_err.exception))
                self.assertNotIn('--restore-http-state', str(prep_err.exception))
                self.assertNotIn('restore-new', str(prep_err.exception))
                with self.assertRaises(ValueError) as rev_err:
                    admin.interview_link_maintenance(self.tmp, str(self.state_path), 'revoke-unfinished',
                                                     reason='upgrade after rollback')
                self.assertIn('interview-links revoke-unfinished', str(rev_err.exception))
                self.assertNotIn('--restore-http-state', str(rev_err.exception))
                self.assertNotIn('restore-new', str(rev_err.exception))
            with patch.object(admin, 'http_service_processes', return_value=[9999]):
                with self.assertRaises(ValueError) as proc_err:
                    admin.interview_link_maintenance(self.tmp, str(self.state_path), 'prepare-downgrade')
                self.assertIn('interview-links prepare-downgrade', str(proc_err.exception))
                self.assertNotIn('--restore-http-state', str(proc_err.exception))
        finally:
            os.close(lock_fd)
        self.assertEqual(before, self.state_path.read_bytes())


class OlderKitInterviewTests(GuestCase):
    """Section 7 rollback boundary against a real previous-release checkout when configured."""

    def test_older_kit_preserves_interview_links_and_ignores_interviews_folder(self):
        import subprocess
        import sys
        previous = os.environ.get('ORCHESTRA_INTERVIEWS_PREVIOUS_KIT') or os.environ.get('ORCHESTRA_POINTER_PREVIOUS_KIT')
        if not previous:
            self.skipTest('set ORCHESTRA_INTERVIEWS_PREVIOUS_KIT to an isolated pre-interviews checkout')
        made = self.create(label='Old kit check', check_code=False)
        self.start(made)
        links_before = copy.deepcopy(self.service.state['interview_links'])
        folder_before = sorted(str(p.relative_to(self.files_root / 'north' / '.interviews'))
                               for p in (self.files_root / 'north' / '.interviews').rglob('*'))
        probe = (
            'import json, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'import http_auth, rooms\n'
            'store = http_auth.Store(Path(sys.argv[2]))\n'
            'assert store.state["schema_version"] == 1\n'
            'assert "interview_links" in store.state\n'
            'store.save()\n'
            'proj = Path(sys.argv[3])\n'
            'assert rooms.list_rooms(proj) == []\n'
            'assert rooms.backup_record(proj) is None\n'
        )
        done = subprocess.run([sys.executable, '-c', probe, previous,
                               str(self.state_path), str(self.files_root / 'north')],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(0, done.returncode, done.stderr)
        reloaded = record_json.loads(self.state_path.read_text(encoding='utf-8'))
        self.assertEqual(1, reloaded['schema_version'])
        self.assertEqual(links_before, reloaded['interview_links'])
        folder_after = sorted(str(p.relative_to(self.files_root / 'north' / '.interviews'))
                              for p in (self.files_root / 'north' / '.interviews').rglob('*'))
        self.assertEqual(folder_before, folder_after)


if __name__ == '__main__':
    unittest.main()
