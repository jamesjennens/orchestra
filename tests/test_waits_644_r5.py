"""kittrial-5bb.644 r5: three parent interactions of the r4 merge (codexjj merge check 91e00ebd; request 01a25434).

- damaged-task-suppresses-wakes: one task whose history does not parse strictly no longer takes the project's
  deadline and wake snapshots down with it. It is recovered tolerantly (r3's H2a) and its waits carry the
  'waits-unreadable' flag; a healthy overdue plan in the same project keeps its deadline and its wake.
- terminal-statuses-override: work --attention and the lanes board read the project's terminal_statuses override,
  as the waiting read does, in both directions ('archived' terminal; 'deferred' not).
- integration-end-missing-event-times: work --attention builds the event-times map the waiting read builds, so a
  passed integration ends the trailing wait there too (G2).
"""
import json
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

import lanes
import waits
import work
import test_waiting_lane_questions as q
import test_waits as t


class DamagedTaskTests(unittest.TestCase):
    def backend(self, rows):
        from http_service import InProcessBackend
        canonical = {'contributions': {r['id']: [] for r in rows}, 'checkpoints': {r['id']: [] for r in rows}}
        backend = InProcessBackend(SimpleNamespace(state={'canonical': canonical},
                                                   store=SimpleNamespace(lock=threading.RLock())))
        backend._project_rows = Mock(return_value=rows)
        backend._review_view = Mock(return_value={'state': 'none', 'requests': []})
        backend.service.state.update(users={t.COORD: {}}, memberships={'pp': {t.COORD: 'coordinator'}})
        return backend

    def plan(self, task):
        row = t.make_task(task, t.LANE_A)
        start = t.BASE_NOW - timedelta(hours=2)
        t.add_checkpoint(row, task + '-plan', start, with_provenance=True)
        t.add_lane_state(row, task + '-lane', task + '-plan', start, waiting_on=t.COORD,
                         expect_by=t.iso(t.BASE_NOW - timedelta(minutes=5)))
        return row

    def damaged(self, shape):
        row = self.plan('pp-bad')
        if shape == 'checkpoint-stamp':
            row['comments'][0]['created_at'] = ''
        else:
            row['comments'].append(t.make_comment('c-late', 'Ran the bench.', t.LANE_A,
                                                  t.BASE_NOW - timedelta(hours=1)))
            row['comments'][-1]['created_at'] = 'not-a-time'
        return row

    def test_one_damaged_task_keeps_the_healthy_deadline_and_wake(self):
        control = self.backend([self.plan('pp-ok')])
        self.assertEqual(['pp-ok'], [i['task'] for i in control.deadline_snapshot('pp', t.BASE_NOW)['items']])
        self.assertEqual(['pp-ok'], [i['task'] for i in control.wake_snapshot('pp', t.BASE_NOW)['items']])
        for shape in ('checkpoint-stamp', 'later-comment'):
            with self.subTest(damage=shape):
                backend = self.backend([self.plan('pp-ok'), self.damaged(shape)])
                deadlines = [i['task'] for i in backend.deadline_snapshot('pp', t.BASE_NOW)['items']]
                wakes = [i['task'] for i in backend.wake_snapshot('pp', t.BASE_NOW)['items']]
                self.assertIn('pp-ok', deadlines)
                self.assertIn('pp-ok', wakes)
                self.assertIn('pp-bad', wakes)                 # recovered tolerantly (H2a), not dropped

    def test_the_damaged_tasks_own_wait_is_recovered_not_dropped(self):
        # H2a's shape (a question, then a later comment whose stamp does not parse): the tolerant walk keeps the wait,
        # so the coordinator still owes it, in the deadlines and in the wakes, beside the healthy task.
        damaged = q.question_row('pp-bad', t.BASE_NOW - timedelta(hours=5))
        damaged['comments'].append(t.make_comment('c-late', 'Ran the bench.', t.LANE_A, t.BASE_NOW - timedelta(hours=1)))
        damaged['comments'][-1]['created_at'] = 'not-a-time'
        backend = self.backend([self.plan('pp-ok'), damaged])
        deadlines = {i['task']: sorted(i['reasons']) for i in backend.deadline_snapshot('pp', t.BASE_NOW)['items']}
        self.assertEqual(['move-overdue', 'wait-overdue'], deadlines.get('pp-bad'))
        self.assertEqual(['move-overdue', 'wait-overdue'], deadlines.get('pp-ok'))
        wakes = {i['task']: i['role'] for i in backend.wake_snapshot('pp', t.BASE_NOW)['items']}
        self.assertEqual({'pp-ok': 'coordinator', 'pp-bad': 'coordinator'}, wakes)

    def test_a_task_whose_tolerant_read_raises_too_takes_nothing_else_down(self):
        real = waits._task_episodes_and_waits

        def unreadable(row, *args, **kwargs):
            if row['id'] == 'pp-bad':
                raise ValueError('unreadable even tolerantly')
            return real(row, *args, **kwargs)
        backend = self.backend([self.plan('pp-ok'), self.plan('pp-bad')])
        with mock.patch.object(waits, '_task_episodes_and_waits', unreadable):
            self.assertIn('pp-ok', [i['task'] for i in backend.deadline_snapshot('pp', t.BASE_NOW)['items']])
            self.assertIn('pp-ok', [i['task'] for i in backend.wake_snapshot('pp', t.BASE_NOW)['items']])


class UnreadableTaskOfferTests(DamagedTaskTests):
    """kittrial-5bb.644 r6 (request-changes 01a25469, codexjj r5 delta): when even the TOLERANT re-read fails, the
    task gets no inferred move or wake, it is reported (id and reason), and the deadline snapshot and both wake
    snapshots are INCOMPLETE, so reconciliation withdraws none of its pending coordinator offers."""

    def question(self):
        return q.question_row('pp-bad', t.BASE_NOW - timedelta(hours=5))

    def unreadable(self):
        real = waits._task_episodes_and_waits

        def raising(row, *args, **kwargs):
            if row['id'] == 'pp-bad':
                raise ValueError('unreadable even tolerantly')
            return real(row, *args, **kwargs)
        return mock.patch.object(waits, '_task_episodes_and_waits', raising)

    def observe(self, queue, snapshot):
        import wake_delivery
        return queue.observe('pp', {t.COORD, t.LANE_A}, snapshot['items'], allowed={t.COORD, t.LANE_A},
                             complete=snapshot.get('complete') is True)

    def clock(self, step):
        return t.BASE_NOW.timestamp() + step

    def offers(self, state, task):
        return sorted((row['recipient'] == t.COORD, row['reason'], row['state'])
                      for row in state['wake_requests'].values() if row.get('task') == task)

    def test_the_unreadable_task_is_reported_and_every_snapshot_is_incomplete(self):
        backend = self.backend([self.plan('pp-ok'), self.question()])
        with self.unreadable():
            deadline = backend.deadline_snapshot('pp', t.BASE_NOW, include_wakes=True)
            wake = backend.wake_snapshot('pp', t.BASE_NOW)
        for snapshot in (deadline, deadline['wake_candidates'], wake):
            self.assertIs(False, snapshot['complete'])
            self.assertEqual(['pp-bad'], [row['task'] for row in snapshot['unreadable_tasks']])
            self.assertTrue(all(row['reason'] for row in snapshot['unreadable_tasks']))
            self.assertNotIn('pp-bad', [item['task'] for item in snapshot['items']])   # no inferred move or wake
            self.assertIn('pp-ok', [item['task'] for item in snapshot['items']])       # healthy rows still computed

    def test_pending_coordinator_offers_survive_the_failure_and_the_recovery(self):
        import wake_delivery
        backend = self.backend([self.plan('pp-ok'), self.question()])
        state = {}
        self.observe(wake_delivery.Queue(state, self.clock(0)), backend.wake_snapshot('pp', t.BASE_NOW))
        before = self.offers(state, 'pp-bad')
        self.assertTrue(before and all(coordinator and phase == 'pending' for coordinator, _r, phase in before))
        with self.unreadable():
            self.observe(wake_delivery.Queue(state, self.clock(1)), backend.wake_snapshot('pp', t.BASE_NOW))
        self.assertEqual(before, self.offers(state, 'pp-bad'))            # not withdrawn; no assignee offer added
        self.observe(wake_delivery.Queue(state, self.clock(2)), backend.wake_snapshot('pp', t.BASE_NOW))
        self.assertEqual(before, self.offers(state, 'pp-bad'))            # the recovery finds them still pending

    def test_partial_read_control_keeps_every_offer_pending(self):
        import wake_delivery
        damaged = self.question()
        damaged['comments'].append(t.make_comment('c-late', 'Ran the bench.', t.LANE_A, t.BASE_NOW - timedelta(hours=1)))
        backend = self.backend([self.plan('pp-ok'), self.question()])
        state = {}
        self.observe(wake_delivery.Queue(state, self.clock(0)), backend.wake_snapshot('pp', t.BASE_NOW))
        damaged['comments'][-1]['created_at'] = 'not-a-time'                 # read tolerantly from here on
        backend._project_rows = Mock(return_value=[self.plan('pp-ok'), damaged])
        before = sorted(state['wake_requests'])
        self.assertGreaterEqual(len(before), 3)               # both tasks' coordinator offers, overdue ones too
        snapshot = backend.wake_snapshot('pp', t.BASE_NOW)
        self.assertIs(True, snapshot['complete'])
        self.observe(wake_delivery.Queue(state, self.clock(1)), snapshot)
        self.assertEqual(before, sorted(state['wake_requests']))
        self.assertEqual({'pending'}, {row['state'] for row in state['wake_requests'].values()})


class TerminalOverrideTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.jdir = Path(scratch.name) / q.PROJECT
        self.jdir.mkdir()
        (self.jdir / waits.ESCALATION_CONFIG_FILE).write_text(
            json.dumps({'terminal_statuses': ['closed', 'archived']}), encoding='utf-8')

    def row(self, status):
        return q.question_row('t-' + status, q.BASE_NOW - timedelta(hours=5), status=status)

    def waiting_total(self, row):
        return waits.read([row], q.COORD, q.default_reg(), ['--on-me', '--json'], now=q.BASE_NOW,
                          project=q.PROJECT, operators=[q.COORD], journal=self.jdir)['total']

    def attention(self, row):
        return work.queue([row], q.COORD, ['--attention'], operators=[q.COORD], now=q.BASE_NOW,
                          journal=self.jdir)['deadline_attention']['items']

    def attention_reasons(self, row):
        return sorted(reason for item in self.attention(row) for reason in item.get('reasons') or ())

    def held(self, row):
        return lanes.held_task(row, row['id'], q.LANE_A, q.BASE_NOW, 900, operators=[q.COORD],
                               project=q.PROJECT, journal=self.jdir)

    def test_archived_is_terminal_on_every_path(self):
        row = self.row('archived')
        self.assertEqual(0, self.waiting_total(row))                     # the waiting read (already right)
        self.assertEqual([], self.attention(row))                  # no wait-overdue, no move-overdue, nobody named
        self.assertEqual([], waits.task_wait_summary(row, row['id'], q.LANE_A, q.BASE_NOW, operators=[q.COORD],
                                                     project=q.PROJECT, journal=self.jdir))
        self.assertNotIn('waiting_too_long', self.held(row)['flags'])

    def test_deferred_is_not_terminal_on_every_path(self):
        row = self.row('deferred')
        self.assertEqual(1, self.waiting_total(row))
        [item] = self.attention(row)
        self.assertEqual((['move-overdue', 'wait-overdue'], q.COORD), (sorted(item['reasons']), item['recipient']))
        self.assertEqual(1, len(waits.task_wait_summary(row, row['id'], q.LANE_A, q.BASE_NOW, operators=[q.COORD],
                                                        project=q.PROJECT, journal=self.jdir)))
        self.assertIn('waiting_too_long', self.held(row)['flags'])

    def test_without_an_override_the_default_still_holds(self):
        (self.jdir / waits.ESCALATION_CONFIG_FILE).unlink()
        self.assertNotIn('wait-overdue', self.attention_reasons(self.row('deferred')))   # default: terminal
        self.assertIn('wait-overdue', self.attention_reasons(self.row('archived')))      # default: not


class IntegrationEndTests(unittest.TestCase):
    def test_a_passed_integration_clears_work_attentions_wait_overdue(self):
        reviewer = q.actor_id('reviewer-1')
        asked = q.BASE_NOW - timedelta(hours=7)

        def ask_first(row):
            q.add_checkpoint(row, row['id'] + '-cp1', asked, open_items=list(q.QUESTION))
            q.add_lane_state(row, row['id'] + '-ls1', row['id'] + '-cp1', asked,
                             state='waiting-on-coordinator', waiting_on='coordinator')

        row, events = q.integrated_task('t-gin', approver=reviewer, before=ask_first)
        self.assertEqual(0, q.read_on_me([row] + events)['total'])        # the waiting read ends it (G2)
        items = work.queue([row] + events, q.COORD, ['--attention'], operators=[q.COORD],
                           now=q.BASE_NOW)['deadline_attention']['items']
        self.assertNotIn('wait-overdue', [r for item in items for r in item.get('reasons') or ()])
        # Control: approved but not integrated, the wait is still open and still overdue.
        row, events = q.integrated_task('t-gin-n', approver=reviewer, before=ask_first)
        row['labels'] = []
        items = work.queue([row], q.COORD, ['--attention'], operators=[q.COORD],
                           now=q.BASE_NOW)['deadline_attention']['items']
        self.assertIn('wait-overdue', [r for item in items for r in item.get('reasons') or ()])


if __name__ == '__main__':
    unittest.main()
