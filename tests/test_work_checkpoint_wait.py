"""Owned checkpoint waits survive the compact recurring work read."""
import copy
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import briefing
import work
from test_briefing import rows, checkpoint, append_checkpoint, TASK
import test_work_queue
import test_waits


class NamedMoveTests(unittest.TestCase):
    def plan(self, explicit=True):
        t = test_waits
        started = t.BASE_NOW - timedelta(hours=1)
        row = t.make_task('pp-1', t.LANE_A)
        t.add_checkpoint(row, 'plan', started, with_provenance=True,
                         next_action='Wait for coordinator verification' if not explicit else 'Await verification')
        if explicit:
            t.add_lane_state(row, 'lane', 'plan', started, expect_by=t.iso(t.BASE_NOW))
        return row, started

    def read(self, row):
        t = test_waits
        return work.queue([row], t.LANE_A, ['--mine'], operators=[t.COORD])['items'][0]

    def test_waiting_plan_moves_to_coordinator_until_authorized_verdict(self):
        t = test_waits
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                row, started = self.plan(explicit)
                for text, author in [('Received, checking', t.COORD), ('VERIFIED', t.OTHER)]:
                    row['comments'].append(t.make_comment('ack-' + author, text, author, started + timedelta(minutes=1)))
                item = self.read(row)
                self.assertEqual((item['whose_move'], item['next_actor'], item['next_actor_id']),
                                 ('coordinator', 'coordinator', t.COORD))
                if explicit:
                    self.assertEqual(item['due_at'], t.iso(t.BASE_NOW))
                [owed] = work.queue([row], t.COORD, ['--mine'], operators=[t.COORD])['items']
                self.assertEqual((owed['whose_move'], owed['next_actor']), ('you', 'coordinator'))
                row['comments'].append(t.make_comment('answer', 'VERIFIED', t.COORD, started + timedelta(minutes=2)))
                item = self.read(row)
                self.assertEqual((item['whose_move'], item['next_actor']), ('you', 'assignee'))

    def test_own_job_does_not_move_to_coordinator(self):
        t = test_waits
        row, started = self.plan(False)
        t.add_lane_state(row, 'own-job', 'plan', started, state='waiting-on-own-job',
                         waiting_on=None, job='unit tests', expect_by=t.iso(t.BASE_NOW))
        item = self.read(row)
        self.assertEqual((item['whose_move'], item['next_actor']), ('you', 'assignee'))

    def test_named_request_changes_and_legacy_request(self):
        t = test_waits
        began = t.BASE_NOW - timedelta(hours=1)
        for named in (False, True):
            with self.subTest(named=named):
                row = t.make_task('pp-1', t.LANE_A)
                t.add_contribution(row, 'delivery', began)
                payload = dict(schema_version=1, operation='request-changes', operation_id='review',
                               task=row['id'], previous='delivery', contribution='delivery',
                               items=[{'id': 'fix', 'text': 'Correct the input.'}])
                if named:
                    payload.update(next_actor_id=t.LANE_A, due_at=t.iso(t.BASE_NOW))
                t.add_review_record(row, 'review', began + timedelta(minutes=1), t.COORD, payload)
                item = self.read(row)
                self.assertEqual((item['review_state'], item['next_actor_id']),
                                 ('changes-requested', t.LANE_A))
                self.assertEqual(item.get('due_at'), t.iso(t.BASE_NOW) if named else None)
                self.assertEqual(item.get('move_needs_triage', False), not named)

    def test_an_unmoved_plain_work_row_omits_the_bare_actor_id(self):
        t = test_waits
        item = self.read(t.make_task('pp-1', t.LANE_A))
        self.assertEqual(item['next_actor'], 'assignee')
        self.assertNotIn('next_actor_id', item)

    def test_reassignment_moves_changes_to_the_live_assignee_without_the_old_due_time(self):
        t = test_waits
        row = t.make_task('pp-1', t.LANE_A)
        began = t.BASE_NOW - timedelta(hours=1)
        t.add_contribution(row, 'delivery', began)
        verdict = dict(schema_version=1, operation='request-changes', operation_id='review',
                       task=row['id'], previous='delivery', contribution='delivery',
                       items=[{'id': 'fix', 'text': 'Correct the input.'}],
                       next_actor_id=t.LANE_A, due_at=t.iso(t.BASE_NOW))
        t.add_review_record(row, 'review', began + timedelta(minutes=1), t.COORD, verdict)
        row['assignee'] = t.OTHER
        [item] = work.queue([row], t.OTHER, ['--mine'], operators=[t.COORD])['items']
        self.assertEqual((item['whose_move'], item['next_actor'], item['next_actor_id']),
                         ('you', 'assignee', t.OTHER))
        self.assertTrue(item['move_needs_triage'])
        self.assertNotIn('due_at', item)

    def test_service_attention_is_bounded_after_ordering_and_reports_incomplete(self):
        t = test_waits
        visible = []
        began = t.BASE_NOW - timedelta(hours=5)
        for index in reversed(range(1002)):
            row = t.make_task('pp-%04d' % index, t.LANE_A)
            t.add_contribution(row, 'delivery', began)
            visible.append(row)
        result = work.queue(visible, t.COORD, ['--attention'], operators=[t.COORD],
                            now=t.BASE_NOW, attention_service=True)['deadline_attention']
        self.assertEqual(result['total'], 1002)
        self.assertFalse(result['complete'])
        self.assertIsNone(result['next_offset'])
        self.assertEqual([item['task'] for item in result['items']],
                         ['pp-%04d' % i for i in range(1000)])

    def test_review_start_attention_uses_delivery_even_with_only_an_invitation(self):
        t = test_waits
        row = t.make_task('pp-1', t.LANE_A)
        began = t.BASE_NOW - timedelta(hours=5)
        t.add_contribution(row, 'delivery', began)
        t.add_review_record(row, 'invite', began + timedelta(minutes=1), t.LANE_A,
                            dict(schema_version=1, operation='request-review', operation_id='invite',
                                 task=row['id'], previous='delivery', contribution='delivery', reviewer=t.COORD))
        def attention():
            return work.queue([row], t.COORD, ['--attention'], operators=[t.COORD],
                              now=t.BASE_NOW)['deadline_attention']['items']
        [item] = attention()
        self.assertIn('review-start-overdue', item['reasons'])
        row['comments'].append(t.make_comment('start', 'Review started: delivery', t.OTHER,
                                              began + timedelta(minutes=2)))
        self.assertIn('review-start-overdue', attention()[0]['reasons'])
        row['comments'].append(t.make_comment('actual-start', 'Review started: delivery', t.COORD,
                                              began + timedelta(minutes=3)))
        self.assertNotIn('review-start-overdue', attention()[0]['reasons'])

    def test_overdue_move_stays_visible_with_holder_deferral(self):
        t = test_waits
        begun = t.BASE_NOW - timedelta(hours=5)
        row = t.make_task('pp-1', t.LANE_A)
        t.add_contribution(row, 'delivery', begun)
        t.add_review_record(row, 'review', begun + timedelta(minutes=1), t.COORD,
                            dict(schema_version=1, operation='request-changes', operation_id='review',
                                 task=row['id'], previous='delivery', contribution='delivery',
                                 items=[{'id': 'fix', 'text': 'Correct the input.'}],
                                 next_actor_id=t.LANE_A, due_at=t.iso(t.BASE_NOW - timedelta(minutes=1))))
        t.add_checkpoint(row, 'cp', t.BASE_NOW, with_provenance=True)
        resume = t.iso(t.BASE_NOW + timedelta(hours=1))
        t.add_lane_state(row, 'deferred', 'cp', t.BASE_NOW, state='working', waiting_on=None,
                         not_before=resume, defer_reason='Waiting for the build window.')
        result = work.queue([row], t.LANE_A, ['--attention'], operators=[t.COORD], now=t.BASE_NOW)
        [item] = result['deadline_attention']['items']
        self.assertEqual(item['reasons'], ['move-overdue'])
        self.assertEqual(item['deferral'], {'until': resume, 'reason': 'Waiting for the build window.'})


class CheckpointWaitTests(unittest.TestCase):
    def fixture(self, **changes):
        data = rows()
        item = dict(id='approval', kind='blocker',
                    text='Waiting for person:coordinator to verify the plan.', source='plan-comment')
        append_checkpoint(data, 'own-cp', checkpoint(data, open_items=[item],
                          next_action='Read the coordinator answer, then run the approved checks.', **changes))
        return data

    def read(self, data, actor='alice/session'):
        row = work.queue(data, actor, ['--mine'])['items'][0]
        self.assertIn('checkpoint_wait', row)
        return row['checkpoint_wait']

    def test_own_literal_person_action_and_source_are_visible_without_another_read(self):
        data = self.fixture()
        before = copy.deepcopy(data)
        with patch.object(briefing, 'checkpoint_state', wraps=briefing.checkpoint_state) as parse:
            for _ in range(2):
                wait = self.read(data)
                self.assertEqual(wait['status'], 'recorded')
                self.assertEqual((wait['checkpoint'], wait['author'], wait['is_current'], wait['active']),
                                 ('own-cp', 'alice/session', True, True))
                self.assertEqual(wait['items'][0]['text']['text'],
                                 'Waiting for person:coordinator to verify the plan.')
                self.assertEqual(wait['items'][0]['source']['text'], 'plan-comment')
                self.assertIn('coordinator answer', wait['next_action']['text'])
            self.assertEqual(parse.call_count, 2)  # One linked parse per queue read.
        self.assertEqual(data, before)

    def test_nonblocking_items_do_not_become_waits_or_invent_a_recipient(self):
        data = rows()
        items = [dict(id=k, kind=k, text='Discuss with the owner.', source='discussion')
                 for k in ('question', 'decision', 'correction')]
        items.append(dict(id='dep', kind='dependency', text='Need the missing artifact.', source='build'))
        append_checkpoint(data, 'own-cp', checkpoint(data, open_items=items))
        wait = self.read(data)
        self.assertEqual([x['id'] for x in wait['items']], ['dep'])
        self.assertEqual((wait['total'], wait['omitted']), (1, 0))
        self.assertNotIn('person', wait['items'][0])
        self.assertEqual(wait['items'][0]['text']['text'], 'Need the missing artifact.')

    def test_latest_own_checkpoint_is_explicitly_historical_after_another_author(self):
        data = self.fixture()
        append_checkpoint(data, 'other-cp', checkpoint(data, open_items=[],
                          resolved=[dict(id='approval', reason='Verified.', evidence='answer')]))
        data[0]['comments'][-1]['author'] = 'bob/session'
        wait = self.read(data)
        self.assertEqual(wait['checkpoint'], 'own-cp')
        self.assertFalse(wait['is_current'])
        self.assertFalse(wait['active'])
        self.assertEqual(wait['total'], 1)
        self.assertEqual(work.queue(data, 'alice/session', ['--mine'])['items'][0]['blocking_items'], 0)

    def test_newest_own_checkpoint_resolves_wait_instead_of_retaining_older_text(self):
        data = self.fixture()
        append_checkpoint(data, 'resolved-cp', checkpoint(data, open_items=[],
                          resolved=[dict(id='approval', reason='Verified.', evidence='answer')],
                          next_action='Implement the acknowledged plan.'))
        wait = self.read(data)
        self.assertEqual((wait['checkpoint'], wait['total'], wait['items']), ('resolved-cp', 0, []))
        self.assertEqual(wait['next_action']['text'], 'Implement the acknowledged plan.')

    def test_reassignment_and_exact_http_actor_isolation_never_relabel_another_wait(self):
        data = self.fixture()
        data[0]['assignee'] = 'bob/session'
        self.assertEqual(self.read(data, 'bob/session')['status'], 'none')
        data[0]['assignee'] = 'http/agent/b'
        data[0]['comments'][-1]['author'] = 'http/agent/a'
        self.assertEqual(self.read(data, 'http/agent/b')['status'], 'none')
        # An operator's unfiltered queue is not an owned resume projection.
        wait = work.queue(data, 'operator', [])['items'][0]['checkpoint_wait']
        self.assertEqual(wait['status'], 'not-owned')
        self.assertEqual(wait['items'], [])

    def test_missing_invalid_and_forked_histories_remain_distinct_and_unknown_safe(self):
        self.assertEqual(self.read(rows())['status'], 'none')
        for fork in (False, True):
            data = self.fixture()
            if fork:
                extra = copy.deepcopy(data[0]['comments'][-1]); extra['id'] = 'fork'
                data[0]['comments'].append(extra)
            else:
                data[0]['comments'].append(dict(id='bad', author='alice/session', text=briefing.PREFIX+'{}'))
            wait = self.read(data)
            self.assertEqual((wait['status'], wait['total'], wait['active']), ('unknown', None, None))
            self.assertEqual(wait['items'], [])
            self.assertIsNone(wait['next_action'])

    def test_bounded_projection_escapes_terminal_controls_and_reports_every_omission(self):
        data = rows()
        items = [dict(id='wait-'+str(i), kind='blocker', text='\x1b'*400 if i < 3 else 'Need an answer.',
                      source='\x07'*240 if i < 3 else 'plan')
                 for i in range(100)]
        append_checkpoint(data, 'own-cp', checkpoint(data, open_items=items, next_action='\x1b'*600))
        wait = self.read(data)
        self.assertEqual((len(wait['items']), wait['total'], wait['omitted']), (3, 100, 97))
        self.assertNotIn('\x1b', str(wait)); self.assertNotIn('\x07', str(wait))
        self.assertEqual(len(wait['items'][0]['text']['text']), 400)
        self.assertEqual(wait['items'][0]['text']['omitted_chars'], 2000)
        self.assertEqual(len(wait['next_action']['text']), 600)
        self.assertEqual(wait['next_action']['omitted_chars'], 3000)

    def test_delivered_review_retains_authored_wait_as_context_without_activating_it(self):
        data = self.fixture()
        test_work_queue.add(data, test_work_queue.contribute(), 'delivery', 'alice/session')
        row = work.queue(data, 'alice/session', ['--mine'])['items'][0]
        self.assertEqual(row['review_state'], 'awaiting-review')
        self.assertFalse(row['checkpoint_wait']['active'])
        self.assertEqual(row['checkpoint_wait']['total'], 1)

    def test_a_closed_task_never_reads_as_an_active_owned_wait(self):
        """kittrial-5bb.219 addition (b): pinned by a direct call, not through the queue.

        `work.queue` cannot hand this function a closed row with a wait still active: a
        closed task is listed only while its review is changes-requested,
        awaiting-integration or error, and all of those are delivered, so `active` is
        already false. The clause is therefore pinned here, where it is reachable, so a
        mutant that drops it fails a test.
        """
        data = self.fixture()
        row = data[0]
        row['status'] = 'closed'
        state = briefing.checkpoint_state(row, normalize=False)
        wait = work.checkpoint_wait(row, 'alice/session', state)
        self.assertEqual((wait['status'], wait['total'], wait['active']), ('recorded', 1, False))
        # The same checkpoint on the same open row IS an active wait: closure is the
        # difference the clause makes, and nothing else about the projection changes.
        row['status'] = 'open'
        state = briefing.checkpoint_state(row, normalize=False)
        self.assertTrue(work.checkpoint_wait(row, 'alice/session', state)['active'])


if __name__ == '__main__':
    unittest.main()
