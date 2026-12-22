"""kittrial-5bb.748 slice 2: decision due items on the deadline list, on both backends and the route.

PLAN-k748-r2 sections 3.2 and 6: the canonical `work --attention` read (and its `--mine` and service forms),
the endpoint backend's `--attention --limit 1 --json` read, the in-process `deadline_snapshot` (including a row
whose waits cannot be read), the HTTP route for the owner, a coordinator, a viewer and a program coordinator, the
order, two items for one task, and the guards G1-G3. Every test begins by checking that the module exists, so at
base each one FAILs rather than ERRORs.
"""
import sys
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import test_waits as t
import work
try:
    import decision_due
except ImportError:
    decision_due = None

MISSING = 'decision_due.py is missing (kittrial-5bb.748)'
NOW = t.BASE_NOW
PAST = t.iso(NOW - timedelta(hours=1))
FUTURE = t.iso(NOW + timedelta(hours=1))
DATED = 'Release czyp ships in the Saturday slot.'
UNDATED = 'Keep the read-only gate.'
DECISION_REASONS = {'decision-due-overdue', 'decision-due-missing', 'decision-owner-missing',
                    'decision-due-unreadable'}


def decision(task, assignee=None, due_at=None, text=UNDATED, labels=None):
    row = t.make_task(task, assignee, labels=labels, status='open')
    row.update(issue_type='decision', title='Decision ' + task, description=text)
    if due_at is not None:
        row['due_at'] = due_at
    return row


def approved(row, due=None, recipient=None):
    """An approval whose verdict names a recipient and a due time: an overdue coordinator move."""
    began = NOW - timedelta(minutes=20)
    t.add_contribution(row, 'delivery-' + row['id'], began)
    verdict = dict(schema_version=1, operation='approve', operation_id='approved-' + row['id'], task=row['id'],
                   previous='delivery-' + row['id'], contribution='delivery-' + row['id'], summary='Reviewed.')
    if recipient is not None:
        verdict.update(next_actor_id=recipient, due_at=due or t.iso(NOW - timedelta(minutes=5)))
    t.add_review_record(row, 'approved-' + row['id'], began + timedelta(minutes=10), t.COORD, verdict)
    return row


def owned_overdue():
    return decision('dd-own', t.LANE_A, PAST)


def lint():
    return decision('dd-lint', text=DATED)


def unowned_overdue():
    return decision('dd-unowned', due_at=PAST)


def unreadable():
    return decision('dd-bad', due_at='2026-11-01 00:00:00Z', text=DATED)


def deadlines(rows, actor, args=('--attention',), **kw):
    kw.setdefault('operators', [t.COORD])
    return work.queue(rows, actor, list(args), now=NOW, **kw)['deadline_attention']


def by_task(block):
    found = {}
    for entry in block['items']:
        found.setdefault(entry['task'], []).append(entry)
    return found


def decision_items(items):
    return [entry for entry in items if set(entry['reasons']) & DECISION_REASONS]


class Case(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(decision_due, MISSING)


class CanonicalTests(Case):
    def test_the_owner_sees_an_overdue_decision(self):
        items = by_task(deadlines([owned_overdue()], t.LANE_A))
        self.assertEqual(items.get('dd-own'), [{'task': 'dd-own', 'role': 'assignee', 'recipient': t.LANE_A,
                                                'source': None, 'due_at': PAST,
                                                'reasons': ['decision-due-overdue']}])

    def test_another_lane_sees_none_of_them(self):
        rows = [owned_overdue(), lint(), unowned_overdue(), unreadable()]
        self.assertEqual(decision_items(deadlines(rows, t.LANE_B)['items']), [])

    def test_a_coordinator_sees_the_lint_and_the_unowned_items_but_not_an_owned_one(self):
        rows = [owned_overdue(), lint(), unowned_overdue(), unreadable()]
        items = by_task(deadlines(rows, t.COORD))
        self.assertNotIn('dd-own', items)
        self.assertEqual(items['dd-lint'][0]['reasons'], ['decision-due-missing', 'decision-owner-missing'])
        self.assertEqual(items['dd-unowned'][0]['reasons'], ['decision-due-overdue', 'decision-owner-missing'])
        self.assertEqual(items['dd-bad'][0]['reasons'], ['decision-due-unreadable'])
        for task in ('dd-lint', 'dd-unowned', 'dd-bad'):
            with self.subTest(task=task):
                self.assertEqual((items[task][0]['role'], items[task][0]['recipient']), ('coordinator', None))

    def test_a_coordinators_mine_read_lists_the_lint_item_and_never_pads_its_work(self):
        own = t.make_task('pp-own', t.COORD)
        base = work.queue([own], t.COORD, ['--mine', '--attention'], operators=[t.COORD], now=NOW)
        with_rows = work.queue([own, lint(), unowned_overdue()], t.COORD, ['--mine', '--attention'],
                               operators=[t.COORD], now=NOW)
        tasks = by_task(with_rows['deadline_attention'])
        self.assertIn('dd-lint', tasks)
        self.assertIn('dd-unowned', tasks)
        self.assertEqual([entry['task'] for entry in with_rows['items']], [entry['task'] for entry in base['items']])
        self.assertEqual(with_rows['total'], base['total'])

    def test_the_service_read_is_unfiltered(self):
        rows = [owned_overdue(), lint(), unowned_overdue(), unreadable()]
        items = by_task(deadlines(rows, t.LANE_B, attention_service=True))
        self.assertEqual(sorted(items), ['dd-bad', 'dd-lint', 'dd-own', 'dd-unowned'])


class EndpointTests(Case):
    ARGS = ['--attention', '--limit', '1', '--json']

    def test_the_endpoint_read_returns_every_decision_item_past_the_page_limit(self):
        rows = [owned_overdue(), lint(), unreadable()]
        result = work.queue(rows, t.LANE_B, self.ARGS, operators=[t.COORD], now=NOW, attention_service=True)
        block = result['deadline_attention']
        self.assertEqual(sorted(entry['task'] for entry in block['items']), ['dd-bad', 'dd-lint', 'dd-own'])
        self.assertEqual((block['total'], block['complete']), (3, True))

    def test_the_endpoint_backend_passes_the_canonical_block_through(self):
        from http_service import EndpointBackend
        rows = [owned_overdue(), lint(), unreadable()]
        result = work.queue(rows, t.LANE_B, self.ARGS, operators=[t.COORD], now=NOW, attention_service=True)
        backend = object.__new__(EndpointBackend)
        backend.service = SimpleNamespace(bind_actor=lambda *args: 'reviewer', _expiry_now=lambda: 7)
        backend._run = Mock(return_value=result)
        principal = SimpleNamespace(via='session', user_id='reviewer', credential_id=None, session_hash='example')
        self.assertEqual(backend.deadline_snapshot('pp', NOW, principal), result['deadline_attention'])
        self.assertEqual(backend._run.call_args.args[3], self.ARGS)


class InProcessTests(Case):
    def backend(self, rows):
        from http_service import InProcessBackend
        canonical = {'contributions': {}, 'checkpoints': {}}
        backend = InProcessBackend(SimpleNamespace(state={'canonical': canonical},
                                                   store=SimpleNamespace(lock=threading.RLock())))
        backend._project_rows = Mock(return_value=rows)
        backend._review_view = Mock(return_value={'state': 'none', 'requests': []})
        return backend

    def rows(self):
        return [owned_overdue(), lint(), unowned_overdue(), unreadable(), decision('dd-quiet', t.LANE_A, FUTURE)]

    def test_both_backends_list_the_same_decision_items(self):
        snapshot = self.backend(self.rows()).deadline_snapshot('pp', NOW)
        canonical = deadlines(self.rows(), t.LANE_B, attention_service=True)
        key = lambda entry: entry['task']
        self.assertEqual(sorted(decision_items(snapshot['items']), key=key),
                         sorted(decision_items(canonical['items']), key=key))
        self.assertEqual(len(decision_items(snapshot['items'])), 4)

    def test_a_row_whose_waits_cannot_be_read_keeps_its_decision_item(self):
        row = owned_overdue()
        backend = self.backend([row])
        with patch('waits.task_waits_recovering', side_effect=ValueError('damaged waits')):
            snapshot = backend.deadline_snapshot('pp', NOW)
        self.assertEqual([entry['reasons'] for entry in snapshot['items'] if entry['task'] == 'dd-own'],
                         [['decision-due-overdue']])
        self.assertEqual([entry['task'] for entry in snapshot['unreadable_tasks']], ['dd-own'])
        self.assertFalse(snapshot['complete'])



class InProcessWakeGuardTests(unittest.TestCase):
    """G2 on the in-process backend: passes at base and after."""

    def test_g2_the_in_process_wake_scan_is_unchanged_by_a_decision_due_date(self):
        quiet = InProcessTests.backend(self, [decision('dd-own', t.LANE_A)]).wake_snapshot('pp', NOW)
        due = InProcessTests.backend(self, [owned_overdue()]).wake_snapshot('pp', NOW)
        self.assertEqual(due, quiet)


class OrderAndShapeTests(Case):
    def test_overdue_decisions_sort_by_due_date_and_undated_and_unreadable_items_come_last(self):
        early = decision('dd-early', t.LANE_A, t.iso(NOW - timedelta(hours=2)))
        move = approved(t.make_task('pp-move', t.LANE_B), recipient=t.COORD)
        rows = [unreadable(), lint(), move, early]
        items = deadlines(rows, t.LANE_B, attention_service=True)['items']
        self.assertEqual([entry['task'] for entry in items][:2], ['dd-early', 'pp-move'])
        self.assertEqual(sorted(entry['task'] for entry in items[2:]), ['dd-bad', 'dd-lint'])
        bad = [entry for entry in items if entry['task'] == 'dd-bad'][0]
        self.assertIsNone(bad['due_at'])

    def test_a_decision_with_an_overdue_move_and_an_overdue_due_date_gives_two_items(self):
        row = approved(decision('dd-two', t.LANE_A, PAST), recipient=t.COORD)
        items = by_task(deadlines([row], t.COORD, attention_service=True))['dd-two']
        self.assertEqual(sorted(tuple(entry['reasons']) for entry in items),
                         [('decision-due-overdue',), ('move-overdue',)])

    def test_one_unreadable_due_date_never_hides_the_other_items(self):
        move = approved(t.make_task('pp-move', t.LANE_B), recipient=t.COORD)
        items = by_task(deadlines([unreadable(), move, owned_overdue()], t.COORD, attention_service=True))
        self.assertEqual(items['dd-bad'][0]['reasons'], ['decision-due-unreadable'])
        self.assertEqual(items['pp-move'][0]['reasons'], ['move-overdue'])
        self.assertEqual(items['dd-own'][0]['reasons'], ['decision-due-overdue'])


class GuardTests(unittest.TestCase):
    """G1 and G2: these pass at base and after (no module check)."""

    def test_g1_task_rows_with_or_without_a_due_date_give_the_items_they_gave_before(self):
        def rows(with_due):
            plain = t.make_task('pp-plain', t.LANE_A)
            move = approved(t.make_task('pp-move', t.LANE_B), recipient=t.COORD)
            dated = t.make_task('pp-dated', None)
            dated['description'] = DATED
            if with_due:
                for row in (plain, move, dated):
                    row['due_at'] = PAST
            return [plain, move, dated]
        for actor in (t.COORD, t.LANE_A):
            with self.subTest(actor=actor):
                before = deadlines(rows(False), actor, attention_service=True)['items']
                after = deadlines(rows(True), actor, attention_service=True)['items']
                self.assertEqual(after, before)
                self.assertEqual(decision_items(after), [])

    def test_g2_wake_candidates_do_not_change_with_a_decision_due_date(self):
        for actor, args in ((t.COORD, ['--attention', '--wake-candidates']),
                            (t.COORD, ['--mine', '--attention', '--wake-candidates']),
                            (t.LANE_A, ['--mine', '--attention', '--wake-candidates'])):
            with self.subTest(actor=actor, args=args):
                quiet = work.queue([decision('dd-own', t.LANE_A), lint()], actor, args, operators=[t.COORD],
                                   now=NOW, attention_service=True)['wake_candidates']
                due = work.queue([owned_overdue(), lint()], actor, args, operators=[t.COORD],
                                 now=NOW, attention_service=True)['wake_candidates']
                self.assertEqual(due, quiet)


try:
    import test_coordinator_notes as notes
    NoteCase = notes.NoteCase
except Exception:  # pragma: no cover - the harness itself is unavailable
    NoteCase = unittest.TestCase


class RouteTests(NoteCase):
    """GET /v1/projects/north/attention on the in-process service: nick coordinates north, nora owns it, vera is a
    viewer there, and pat owns the program prog that north is an area of."""

    def setUp(self):
        self.assertIsNotNone(decision_due, MISSING)
        super().setUp()

    def actor(self, name):
        principal = self.service.authenticate(self.tokens[name])
        return principal.actor or principal.user_id

    def decision_task(self, title, assignee=None, due_at=None, text=UNDATED):
        made = self.create_task(self.tokens['nora'], 'north', title)
        self.assertIn(made.status, (200, 201), made.data)
        task = self.backend.state['tasks'][made.data['id']]
        task.update(issue_type='decision', description=text, assignee=assignee, status='open')
        if due_at is not None:
            task['due_at'] = due_at
        return made.data['id']

    def due(self, seconds):
        return notes.now_iso(self.clock[0] + seconds)

    def read(self, name, scope=None, project='north'):
        path = '/v1/projects/%s/attention' % project + ('?scope=' + scope if scope else '')
        answer = self.request('GET', path, token=self.tokens[name])
        self.assertEqual(200, answer.status, answer.data)
        return {entry['task']: entry['reasons'] for entry in answer.data['items'] if 'task' in entry}

    def test_the_route_routes_each_item_to_its_audience(self):
        owned = self.decision_task('Owned', assignee=self.actor('nick'), due_at=self.due(-60))
        linted = self.decision_task('Linted', text=DATED)
        unowned = self.decision_task('Unowned', due_at=self.due(-60))
        self.assertEqual(self.read('nick').get(owned), ['decision-due-overdue'])
        coordinator = self.read('nora')
        self.assertNotIn(owned, coordinator)
        self.assertEqual(coordinator.get(linted), ['decision-due-missing', 'decision-owner-missing'])
        self.assertEqual(coordinator.get(unowned), ['decision-due-overdue', 'decision-owner-missing'])
        self.assertEqual({task: reasons for task, reasons in self.read('vera').items()
                          if task in (owned, linted, unowned)}, {})
        # pat reads north's items through the program prog, as a reader of north (test_coordinator_notes).
        membership = '/v1/projects/north/members/' + self.ids['pat']
        self.assertEqual(200, self.request('PUT', membership, {'role': 'viewer'}, token=self.admin).status)
        program = self.read('pat', 'program', project='prog')
        self.assertEqual({owned, linted, unowned} - set(program), set())

    def test_a_viewer_named_as_the_owner_sees_their_own_item_only(self):
        theirs = self.decision_task('Theirs', assignee=self.actor('vera'), due_at=self.due(-60))
        other = self.decision_task('Other', text=DATED)
        seen = self.read('vera')
        self.assertEqual(seen.get(theirs), ['decision-due-overdue'])
        self.assertNotIn(other, seen)


class NextActionsGuardTests(unittest.TestCase):
    """G3: GET /v1/agents/me/next lists the same next_actions with and without a due date on a decision."""

    def test_g3_next_actions_ignore_a_decision_due_date(self):
        import test_agent_attention as aa
        harness = aa.InProcessAttentionTests('test_actor_filter_excludes_somebody_elses_work')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.addCleanup(harness.tearDown)
        task = harness.task('decision')
        claimed = harness.request('POST', '/v1/projects/%s/tasks/%s/claim' % (harness.project, task),
                                  token=harness.secret)
        self.assertEqual(200, claimed.status, claimed.data)
        stored = harness.backend.state['tasks'][task]
        stored['issue_type'] = 'decision'
        before = harness.next()['next_actions']
        stored['due_at'] = '2000-01-01T00:00:00Z'
        after = harness.next()['next_actions']
        self.assertEqual(after, before)


if __name__ == '__main__':
    unittest.main()
