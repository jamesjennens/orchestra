"""kittrial-5bb.750 slice 4: the ``integration-overdue`` deadline reason (plan r11 §3.5, §5 Slice 4).

An approved task that is not integrated 24 h after its approval gets one attention item, always for the
coordinator, on both backends: the host read (``work.queue --attention``) and the in-process service
(``InProcessBackend.deadline_snapshot``). The alert is an attention reason only; no wake is promised.

Every ``now`` is passed in; nothing here reads the wall clock. The predicate is looked up with getattr, so
each test that must fail before the code commit does so by FAIL. A test whose docstring starts with
"Guard" describes base behaviour that must not change, and passes before the code commit too.
"""
import json
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import recovery  # noqa: E402
import review_state  # noqa: E402
import test_waits as t  # noqa: E402
import work  # noqa: E402
from requirements import canonical_bytes  # noqa: E402

MARK = '(kittrial-5bb.750)'
REASON = 'integration-overdue'
APPROVED = t.BASE_NOW                      # the approval's time, on both backends
DAY = timedelta(hours=24)
SECOND = timedelta(seconds=1)
WAIT_DUE = t.iso(APPROVED + timedelta(hours=4))
AGE_DUE = t.iso(APPROVED + DAY)
COMMIT = '1' * 40                          # test_waits.add_contribution's commit
COMMIT_2 = '4' * 40


def at(**delta):
    return APPROVED + timedelta(**delta)


# -- the host fixture ------------------------------------------------------------------------------
def record(row, cid, when, author, operation, **fields):
    """One contribution-review record that follows the row's newest one."""
    previous = next((c['id'] for c in reversed(row['comments'])
                     if c['text'].startswith(t.rw.PREFIX)), None)
    t.add_review_record(row, cid, when, author, dict(
        schema_version=1, operation=operation, operation_id='op-' + cid, task=row['id'],
        previous=previous, **fields))


def approved_row(named=None, due=None, when=APPROVED, task='pp-1'):
    """Contributed 30 minutes before ``when`` and approved at ``when``; assigned to LANE_A."""
    row = t.make_task(task, t.LANE_A)
    t.add_contribution(row, 'delivery', when - timedelta(minutes=30))
    move = {} if named is None else dict(next_actor_id=named, due_at=due)
    record(row, 'approved', when, t.REVIEWER, 'approve', contribution='delivery', summary='Reviewed.', **move)
    return row


def comment(row, when=None, author=t.COORD):
    """A plain comment by someone other than the assignee: base routes the task to the assignee."""
    row['comments'].append(t.make_comment('late-comment', 'Please also look at the log line.', author,
                                          when or at(minutes=30)))
    return row


def contribute_again(row, when):
    first = json.loads(next(c['text'] for c in row['comments'] if c['id'] == 'delivery').split('\n', 1)[1])
    fields = {key: value for key, value in first.items()
              if key not in ('schema_version', 'operation', 'operation_id', 'task', 'previous')}
    record(row, 'delivery-2', when, t.LANE_A, 'contribute',
           **dict(fields, commit=COMMIT_2, supersedes='delivery'))


def scope(order, integration_commit, value='passed', source=COMMIT):
    """One lifecycle integration scope, as ``lifecycle.integration_evidence`` gives it."""
    return {'scope': {'source_commit': source, 'integration_commit': integration_commit},
            'scope_token': 'scope-%d' % order, 'order': order,
            'integrated': {'value': value, 'event_id': 'ev-%d' % order, 'order': order}}


def revert(integration_commit):
    return {'contribution': 'delivery', 'integration_commit': integration_commit, 'comment_id': 'revert-1',
            'reason': 'It broke the build.', 'author': t.COORD, 'timestamp': t.iso(at(hours=2))}


def queue(row, now, *flags, actor=t.COORD, operators=(t.COORD,), scopes=None, reverts=None, service=True):
    return work.queue([row], actor, [*flags, '--attention'], operators=list(operators), now=now,
                      attention_service=service, scopes=None if scopes is None else {row['id']: scopes},
                      reverts=None if reverts is None else {row['id']: reverts})


def host_items(row, now, **options):
    return queue(row, now, **options)['deadline_attention']['items']


def host_review(row, scopes=None, reverts=None):
    return review_state.project(row, scopes, operators=[t.COORD], reverts=reverts or [])


# -- the in-process fixture ------------------------------------------------------------------------
def memory_backend(row, named=None, due=None, state='approved', coordinators=(t.COORD,), when=APPROVED,
                   extra=()):
    """The disposable backend holding the same delivery and approval as :func:`approved_row`."""
    from http_service import InProcessBackend
    move = {} if named is None else dict(next_actor_id=named, due_at=due)
    records = [{'kind': 'contribution', 'id': 'delivery', 'created_at': t.iso(when - timedelta(minutes=30)),
                'actor': t.LANE_A, 'commit': COMMIT, 'base_commit': '2' * 40, 'summary': 'delivered'},
               {'kind': 'approve', 'id': 'approved', 'created_at': t.iso(when), 'actor': t.REVIEWER,
                'contribution_id': 'delivery', 'summary': 'Reviewed.', **move}, *extra]
    row = dict(row, review_state=state)
    backend = InProcessBackend(SimpleNamespace(
        state={'canonical': {'contributions': {row['id']: records}, 'checkpoints': {}},
               'users': {who: {} for who in coordinators},
               'memberships': {'pp': {who: 'coordinator' for who in coordinators}}},
        store=SimpleNamespace(lock=threading.RLock())))
    backend._project_rows = Mock(return_value=[row])
    return backend


def memory_items(row, now, **options):
    return memory_backend(row, **options).deadline_snapshot('pp', now)['items']


class Spy:
    """Records every ``work.deadline_attention`` call; both callers look the name up at call time."""

    def __init__(self):
        self.calls = []

    def __enter__(self):
        real = self.real = work.deadline_attention

        def spied(row, review, role, named, waits, resolver, now, checkpoint_data=None, **extra):
            answer = real(row, review, role, named, waits, resolver, now, checkpoint_data, **extra)
            self.calls.append(SimpleNamespace(
                args=(row, review, role, named, waits, resolver, now, checkpoint_data),
                role=role, named=dict(named), waits=waits, review=review, extra=extra, answer=answer))
            return answer
        self.patch = patch.object(work, 'deadline_attention', spied)
        self.patch.__enter__()
        return self

    def __exit__(self, *exc):
        return self.patch.__exit__(*exc)


class Case(unittest.TestCase):
    maxDiff = None

    def predicate(self):
        found = getattr(work, 'integration_overdue', None)
        self.assertIsNotNone(found, 'work.integration_overdue is missing ' + MARK)
        return found

    def alert(self, items, why):
        """The one item of the read, which must carry the alert once."""
        self.assertEqual([item['task'] for item in items], ['pp-1'], 'not exactly one item: %s %s' % (why, MARK))
        self.assertEqual(items[0]['reasons'].count(REASON), 1, 'the alert is not there once: %s %s' % (why, MARK))
        return items[0]

    def quiet(self, items, why):
        self.assertNotIn(REASON, [reason for item in items for reason in item['reasons']],
                         'an alert that must not be there: %s %s' % (why, MARK))

    def both(self, now, **options):
        """``(backend name, items, spy)`` for the same approval on the two backends."""
        operators = options.pop('coordinators', (t.COORD,))
        with_comment = options.pop('with_comment', False)
        for name in ('host', 'in-process'):
            row = approved_row(**options)
            if with_comment:
                comment(row)
            with Spy() as spy:
                items = (host_items(row, now, operators=operators) if name == 'host'
                         else memory_items(row, now, coordinators=operators, **options))
            yield name, items, spy

    def direct(self, now, *, review=None, row=None, named=None, waits=(), role='coordinator', **extra):
        """``deadline_attention`` itself with an empty wait list, so only the verdict and the age compete."""
        self.predicate()
        row = row or approved_row()
        review = review or host_review(row)
        named = named if named is not None else work.named_move(row, review, 'coordinator', None, t.COORD,
                                                               lambda who: who == t.COORD)
        return work.deadline_attention(row, review, role, named, list(waits), None, now,
                                       coordinator_named=named, **extra)


class BoundaryTests(Case):
    def test_the_predicate_fires_at_exactly_24_hours(self):
        overdue = self.predicate()
        row = approved_row()
        review = host_review(row)
        self.assertIsNone(overdue(row, review, APPROVED + DAY - SECOND), 'early by one second ' + MARK)
        self.assertEqual(overdue(row, review, APPROVED + DAY), (APPROVED + DAY, AGE_DUE),
                         'the alert must fire at exactly 24 h (M16) ' + MARK)
        self.assertEqual(getattr(work, 'INTEGRATION_ALERT_SECONDS', None), 86400)

    def test_the_public_item_gains_the_reason_at_exactly_24_hours(self):
        before = {name: items for name, items, _ in self.both(APPROVED + DAY - SECOND)}
        for name, items in before.items():
            self.quiet(items, name + ' at 24 h minus 1 s')
        for name, items, _ in self.both(APPROVED + DAY):
            with self.subTest(backend=name):
                item = self.alert(items, name + ' at exactly 24 h (M16)')
                [old] = before[name]
                self.assertEqual([r for r in item['reasons'] if r != REASON], old['reasons'],
                                 'only the new reason may differ across the boundary ' + MARK)

    def test_the_displayed_time_is_the_earliest_applicable(self):
        """The delivery-awaiting-integration wait (4 h) is earlier than the age, so it is shown."""
        for name, items, spy in self.both(APPROVED + DAY):
            with self.subTest(backend=name):
                item = self.alert(items, name)
                [call] = spy.calls
                expected = [wait['expect_by'] for wait in call.waits if wait['overdue'] and wait['page_eligible']]
                self.assertEqual(expected, [WAIT_DUE], 'the fixture must have its one 4 h wait')
                self.assertIn('wait-overdue', item['reasons'])
                self.assertEqual(item['due_at'], min(expected + [AGE_DUE]),
                                 'due_at is not the earliest applicable time (M41) ' + MARK)

    def test_with_no_wait_the_24_hour_time_is_shown(self):
        item = self.direct(APPROVED + DAY)
        self.assertEqual((item or {}).get('due_at'), AGE_DUE, 'the age time is not shown ' + MARK)
        self.assertIn(REASON, item['reasons'])


class ClearingTests(Case):
    NOW = at(hours=30)

    def overdue_row(self):
        row = approved_row()
        self.alert(host_items(row, self.NOW), 'the control before clearing')
        return row

    def test_an_integration_pass_for_the_current_commit_clears_it(self):
        overdue = self.predicate()
        row = self.overdue_row()
        passed = [scope(1, 'a' * 40)]
        self.quiet(host_items(row, self.NOW, scopes=passed), 'integrated (M17)')
        review = host_review(row, passed)
        self.assertEqual(review['workflow_state'], 'awaiting-integration',
                         'the raw state must still await, so that only the evidence clears the alert')
        self.assertIsNone(overdue(row, review, self.NOW), 'integration evidence was ignored (M17) ' + MARK)
        self.alert(host_items(row, self.NOW, scopes=[scope(1, 'a' * 40, source='9' * 40)]),
                   'a pass for another commit clears nothing')

    def test_a_pass_that_does_not_match_the_contribution_clears_nothing(self):
        """A-R750S34-05 (agy-M7): the predicate itself, with evidence that review_state would not give."""
        overdue = self.predicate()
        row = approved_row()
        for matches, wanted in ((False, (APPROVED + DAY, AGE_DUE)), (True, None)):
            with self.subTest(matches_contribution=matches):
                review = dict(host_review(row), integration={'fact': 'passed', 'matches_contribution': matches})
                self.assertEqual(overdue(row, review, self.NOW), wanted,
                                 'matches_contribution was not read (agy-M7) ' + MARK)

    def test_a_hold_clears_it(self):
        row = self.overdue_row()
        record(row, 'hold', at(hours=1), t.COORD, 'hold', contribution='delivery', reason='Not release-ready')
        self.assertEqual(host_review(row)['workflow_state'], 'held')
        self.quiet(host_items(row, self.NOW), 'held (M18)')
        self.assertIsNone(self.predicate()(row, host_review(row), self.NOW), 'a held task alerted (M18) ' + MARK)

    def test_a_failed_verification_clears_it(self):
        row = self.overdue_row()
        record(row, 'attest', at(hours=1), t.COORD, 'attest', contribution='delivery', verdict='failed',
               commit=COMMIT, base_commit='2' * 40, method='bundle-verify', reason='It does not verify')
        self.assertEqual(host_review(row)['workflow_state'], 'held')
        self.quiet(host_items(row, self.NOW), 'failed verification (M18)')

    def test_closure_clears_it_on_the_host_queue(self):
        """The host queue has no closed-task guard around its call; active_work drops this row before it."""
        row = self.overdue_row()
        self.quiet(host_items(dict(row, status='closed'), self.NOW), 'closed (M32)')

    def test_a_closed_row_never_alerts_from_the_predicate_itself(self):
        overdue = self.predicate()
        row = approved_row()
        review = host_review(row)
        self.assertIsNotNone(overdue(row, review, self.NOW), 'the open control must be overdue ' + MARK)
        self.assertIsNone(overdue(dict(row, status='closed'), review, self.NOW),
                          'a closed task alerted (M32) ' + MARK)

    def test_a_task_in_any_terminal_status_never_alerts(self):
        """PM ruling 2026-12-25: the terminal statuses the waits use, on both backends and in the predicate."""
        overdue = self.predicate()
        row = self.overdue_row()
        review = host_review(row)
        for status in ('done', 'deferred', 'cancelled', 'tombstone'):
            with self.subTest(status=status):
                ended = dict(row, status=status)
                self.assertIsNone(overdue(ended, review, self.NOW), 'an ended task alerted (X-ended) ' + MARK)
                self.quiet(host_items(ended, self.NOW), 'an ended task on the host (X-ended)')
                self.quiet(memory_items(ended, self.NOW), 'an ended task in process (X-ended)')
        self.assertIsNone(overdue(dict(row, status='closed'), review, self.NOW, ('done',)),
                          'closed must always be terminal (M32) ' + MARK)

    def test_an_explicit_empty_terminal_list_is_not_the_default(self):
        """A-R750S34-04: () leaves only closed terminal; None alone means the waits' default."""
        overdue = self.predicate()
        row = approved_row()
        review = host_review(row)
        done, closed = dict(row, status='done'), dict(row, status='closed')
        self.assertEqual(overdue(done, review, self.NOW, ()), (APPROVED + DAY, AGE_DUE),
                         'an explicit empty list was read as the default (A-R750S34-04) ' + MARK)
        self.assertIsNone(overdue(closed, review, self.NOW, ()), 'closed must always be terminal (M32) ' + MARK)
        self.assertIsNone(overdue(done, review, self.NOW, None), 'None must mean the default (X-ended) ' + MARK)

    def test_the_host_uses_the_projects_own_terminal_statuses(self):
        """PM ruling 2026-12-25: .escalation-config.json's list replaces the default, as it does for the waits."""
        self.predicate()
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / '.escalation-config.json').write_text(json.dumps({'terminal_statuses': ['parked']}))

            def read(status, with_comment, *flags):
                row = dict(approved_row(named=t.COORD, due=t.iso(at(hours=72))), status=status)
                if with_comment:
                    comment(row)
                return work.queue([row], t.COORD, [*flags, '--attention'], operators=[t.COORD], now=self.NOW,
                                  journal=Path(directory))['deadline_attention']['items']
            for with_comment in (False, True):
                for flags in ((), ('--mine',)):
                    with self.subTest(comment=with_comment, flags=flags):
                        self.quiet(read('parked', with_comment, *flags), 'the project calls it ended (X-list)')
                        item = self.alert(read('deferred', with_comment, *flags),
                                          'the project does not call deferred ended (X-list)')
                        self.assertEqual((item['role'], item['recipient'], item['source']),
                                         ('coordinator', t.COORD, 'approved'), 'the wrong move (X-list) ' + MARK)

    def test_a_new_contribution_clears_it(self):
        row = self.overdue_row()
        contribute_again(row, at(hours=1))
        self.assertEqual(host_review(row)['workflow_state'], 'awaiting-review')
        self.quiet(host_items(row, self.NOW), 'a new contribution')

    def void(self, row, target):
        """An operator's void of the review record ``target``, one hour after the approval."""
        text = next(c['text'] for c in row['comments'] if c['id'] == target)
        payload = dict(schema_version=1, operation='void-record', operation_id='void-1', task=row['id'],
                       target=target, target_kind='contribution-review', target_sha256=recovery.digest(text),
                       original=text, reason='Void this record', disposition='void', operator=t.COORD)
        row['comments'].append(t.make_comment('void', recovery.PREFIX + canonical_bytes(payload).decode(),
                                              t.COORD, at(hours=1)))

    def test_voiding_the_approval_clears_it(self):
        """A void ends the approval only this way: it is applied, after the approval, to a CONFLICTING record.

        Here that record is a fork beside the approval. A direct void of the approval is refused: the next test.
        """
        row = self.overdue_row()
        t.add_review_record(row, 'fork', at(minutes=30), t.OTHER, dict(
            schema_version=1, operation='request-changes', operation_id='op-fork', task=row['id'],
            previous='delivery', contribution='delivery', items=[{'id': 'dup', 'text': 'A forked request'}]))
        self.void(row, 'fork')
        review = host_review(row)
        self.assertEqual([(each['target'], each['applied'], each['invalidates_approval'])
                          for each in review['recoveries']], [('fork', True, True)],
                         'the void must be applied and must end the approval ' + MARK)
        self.assertEqual(review['workflow_state'], 'awaiting-review')
        self.quiet(host_items(row, self.NOW), 'the approval voided')

    def test_a_refused_direct_void_of_the_approval_does_not_stop_the_alert(self):
        """A-R750S34-03: the approval is part of the surviving history, so its void is refused and changes nothing."""
        row = self.overdue_row()
        before = host_items(row, self.NOW)
        self.void(row, 'approved')
        review = host_review(row)
        self.assertEqual([(each['target'], each['applied'], each['disposition']) for each in review['recoveries']],
                         [('approved', False, 'refused')], 'the direct void must be refused ' + MARK)
        self.assertEqual(review['workflow_state'], 'awaiting-integration')
        self.assertIsNotNone(self.predicate()(row, review, self.NOW), 'a refused void hid the alert ' + MARK)
        item = self.alert(host_items(row, self.NOW), 'a refused void hid the alert')
        self.assertEqual(item['due_at'], before[0]['due_at'])


class RestoringTests(Case):
    NOW = at(hours=30)
    FIRST, SECOND_PASS = 'a' * 40, 'b' * 40

    def test_releasing_the_hold_restores_it_at_once(self):
        row = approved_row()
        record(row, 'hold', at(hours=1), t.COORD, 'hold', contribution='delivery', reason='Not release-ready')
        self.quiet(host_items(row, self.NOW), 'held')
        record(row, 'release', self.NOW - SECOND, t.COORD, 'release-hold', contribution='delivery', hold='hold',
               reason='Ready now')
        self.alert(host_items(row, self.NOW), 'the hold is released and the approval is already old enough')

    def test_reverting_the_last_effective_pass_restores_it(self):
        row = approved_row()
        passed = [scope(1, self.FIRST)]
        self.quiet(host_items(row, self.NOW, scopes=passed), 'integrated')
        self.alert(host_items(row, self.NOW, scopes=passed, reverts=[revert(self.FIRST)]),
                   'a revert of the last effective pass restores the alert (M34)')

    def test_a_newest_failed_scope_beside_a_standing_pass_stays_clear(self):
        row = approved_row()
        self.alert(host_items(row, self.NOW, scopes=[scope(1, self.FIRST, 'failed')]), 'only a failed scope')
        self.quiet(host_items(row, self.NOW, scopes=[scope(1, self.FIRST), scope(2, self.SECOND_PASS, 'failed')]),
                   'a pass still governs')

    def test_reverting_one_pass_while_another_governs_stays_clear(self):
        row = approved_row()
        passed = [scope(1, self.FIRST), scope(2, self.SECOND_PASS)]
        self.quiet(host_items(row, self.NOW, scopes=passed, reverts=[revert(self.SECOND_PASS)]),
                   'the other pass still governs')
        self.alert(host_items(row, self.NOW, scopes=passed,
                              reverts=[revert(self.FIRST), revert(self.SECOND_PASS)]), 'every pass reverted (M34)')

    def test_a_renewed_approval_restarts_the_clock(self):
        row = approved_row()
        contribute_again(row, at(hours=10))
        record(row, 'approved-2', at(hours=11), t.REVIEWER, 'approve', contribution='delivery-2',
               summary='Reviewed again.')
        self.quiet(host_items(row, self.NOW), 'the newer approval is 19 h old')
        self.quiet(host_items(row, at(hours=35) - SECOND), 'the newer approval is 24 h old less one second')
        self.alert(host_items(row, at(hours=35)), 'the newer approval is 24 h old')
        self.assertEqual(self.predicate()(row, host_review(row), at(hours=35)),
                         (at(hours=35), t.iso(at(hours=35))))


class RoutingTests(Case):
    NOW = at(hours=25)

    def test_after_a_comment_the_item_is_still_the_coordinators(self):
        row = comment(approved_row())
        with Spy() as spy:
            items = host_items(row, self.NOW)
        self.assertEqual(spy.calls[0].role, 'assignee', 'the fixture must reach the assignee branch')
        item = self.alert(items, 'the comment routed the task to the assignee (M33)')
        self.assertEqual((item['role'], item['recipient']), ('coordinator', t.COORD),
                         'the alert went to the assignee (M20) ' + MARK)

    def test_a_second_coordinator_sees_it(self):
        named = dict(named=t.COORD, due=t.iso(at(hours=72)))
        for name, items, _ in self.both(self.NOW, coordinators=(t.COORD, t.OTHER), **named):
            with self.subTest(backend=name):
                item = self.alert(items, name)
                self.assertEqual(item['recipient'], t.COORD)
                self.assertTrue(work.attention_for(item, t.OTHER, True),
                                'a second coordinator does not see the alert (M33) ' + MARK)
        items = host_items(approved_row(**named), self.NOW, actor=t.OTHER, operators=(t.COORD, t.OTHER),
                           service=False)
        self.alert(items, 'the second coordinator reads their own attention (M33)')

    def test_mine_attention_shows_it_to_the_named_coordinator(self):
        for label, prepare in (('no comment', lambda row: row), ('a post-approval comment', comment)):
            with self.subTest(case=label):
                row = prepare(approved_row(named=t.COORD, due=t.iso(at(hours=72))))
                answer = queue(row, self.NOW, '--mine', operators=(t.COORD, t.OTHER), service=False)
                item = self.alert(answer['deadline_attention']['items'],
                                  'work --mine --attention, %s (M33)' % label)
                self.assertEqual(item['recipient'], t.COORD)
                self.assertEqual([entry['task'] for entry in answer['items']], ['pp-1'])

    def test_a_non_coordinator_assignee_does_not_get_it(self):
        row = comment(approved_row())
        item = self.alert(host_items(row, self.NOW), 'the control')
        self.assertFalse(work.attention_for(item, t.LANE_A, False),
                         'the assignee got the coordinator alert (M20) ' + MARK)
        self.assertEqual(host_items(row, self.NOW, actor=t.LANE_A, service=False), [])


class DirectCallTests(Case):
    def test_without_coordinator_named_the_recipient_is_never_the_assignee(self):
        """A-R750S34-02 (agy-M9): a direct call for the assignee's move that leaves coordinator_named out."""
        self.predicate()
        row = comment(approved_row())
        item = work.deadline_attention(row, host_review(row), 'assignee', {'next_actor_id': t.LANE_A}, [], None,
                                       at(hours=25))
        self.assertIn(REASON, item['reasons'])
        self.assertEqual((item['role'], item['recipient']), ('coordinator', None),
                         'the assignee got the coordinator alert (agy-M9) ' + MARK)


class EarlierApprovalDeadlineTests(Case):
    """D08: a newer comment and an approval deadline that passed before it."""
    NOW = at(hours=25)
    DUE = t.iso(APPROVED + timedelta(hours=2))

    def check(self, with_comment, roles):
        for name, items, spy in self.both(self.NOW, named=t.COORD, due=self.DUE, with_comment=with_comment,
                                          coordinators=(t.COORD, t.OTHER)):
            with self.subTest(backend=name):
                self.assertEqual([call.role for call in spy.calls], [roles[name]],
                                 'the role computed before deadline_attention')
                item = self.alert(items, name)
                self.assertEqual(item['reasons'].count('move-overdue'), 1,
                                 "the approval's earlier deadline was lost (M50) " + MARK)
                self.assertEqual((item['role'], item['recipient'], item['source'], item['due_at']),
                                 ('coordinator', t.COORD, 'approved', self.DUE),
                                 "not the coordinator's approval move (M50, M41) " + MARK)

    def test_a_newer_comment_keeps_the_earlier_approval_deadline(self):
        # The in-process role comes from next_actor, which answers coordinator for an approved task, so only
        # the host takes the assignee-to-coordinator branch here.
        self.check(True, {'host': 'assignee', 'in-process': 'coordinator'})

    def test_the_same_approval_without_a_comment_gives_the_same_item(self):
        self.check(False, {'host': 'coordinator', 'in-process': 'coordinator'})


class NoSingleCoordinatorTests(Case):
    def test_the_item_is_built_with_a_null_recipient(self):
        """Two coordinators, and an approval that names none, or one who is not a coordinator."""
        for label, named in (('names no coordinator', {}),
                             ('names a non-coordinator', dict(named=t.LANE_B, due=t.iso(at(hours=72))))):
            for with_comment in (False, True):
                try:
                    found = list(self.both(at(hours=25), coordinators=(t.COORD, t.OTHER),
                                           with_comment=with_comment, **named))
                except KeyError as error:
                    self.fail('no single coordinator raised KeyError %s (M61) %s' % (error, MARK))
                for name, items, _ in found:
                    with self.subTest(approval=label, comment=with_comment, backend=name):
                        item = self.alert(items, 'no single coordinator (M61)')
                        self.assertEqual((item['role'], item['recipient'], item['source']),
                                         ('coordinator', None, 'approved'))


class UnderADayTests(Case):
    def test_guard_under_24_hours_each_backend_keeps_its_own_base_item(self):
        """Guard (G1): under 24 h, a commented approval gives exactly the item of the call without
        ``coordinator_named``: the assignee's on the host, the coordinator's in process."""
        expected = {'host': ('assignee', t.LANE_A, None), 'in-process': ('coordinator', t.COORD, 'approved')}
        for name, items, spy in self.both(at(hours=23), named=t.COORD, due=t.iso(at(hours=2)), with_comment=True):
            with self.subTest(backend=name):
                [item] = items
                self.assertEqual((item['role'], item['recipient'], item['source']), expected[name],
                                 'base routing under 24 h changed ' + MARK)
                self.quiet(items, 'under 24 h')
                # Written out, not recomputed: this test also passes at the base, so these ARE the base's items.
                self.assertEqual(item, dict(
                    task='pp-1', role=expected[name][0], recipient=expected[name][1], source=expected[name][2],
                    due_at=WAIT_DUE if name == 'host' else t.iso(at(hours=2)),
                    reasons=['wait-overdue'] if name == 'host' else ['move-overdue', 'wait-overdue']),
                    'not the base output ' + MARK)

    def test_guard_a_task_with_no_approval_is_unchanged(self):
        """Guard (G1): a delivery awaiting review for days gives the item it gave at base."""
        row = t.make_task('pp-1', t.LANE_A)
        t.add_contribution(row, 'delivery', APPROVED)
        with Spy() as spy:
            [item] = host_items(row, at(hours=72))
        self.assertEqual(item, {'task': 'pp-1', 'role': 'reviewer', 'recipient': t.COORD, 'source': 'delivery',
                                'due_at': WAIT_DUE, 'reasons': ['wait-overdue', 'review-start-overdue']})
        self.assertEqual(item, spy.real(*spy.calls[0].args))
        backend = memory_backend(row, state='awaiting-review')
        backend.state['contributions']['pp-1'].pop()                    # no approve record
        [item] = backend.deadline_snapshot('pp', at(hours=72))['items']
        self.assertEqual((item['role'], item['reasons']), ('reviewer', ['wait-overdue', 'review-start-overdue']))
        self.assertEqual(host_items(t.make_task('pp-2', t.LANE_A), at(hours=72)), [])


class OneItemTests(Case):
    NOW = at(hours=30)

    def cases(self):
        early, late = t.iso(at(hours=2)), t.iso(at(hours=29))
        return (('the verdict due first', dict(named=t.COORD, due=early), early, early,
                 ['move-overdue', REASON]),
                ('the verdict due later', dict(named=t.COORD, due=late), AGE_DUE, WAIT_DUE,
                 ['move-overdue', REASON]),
                ('no verdict metadata', {}, AGE_DUE, WAIT_DUE, ['verdict-metadata-missing', REASON]))

    def test_the_verdict_and_the_age_alone(self):
        for label, options, direct_due, _, reasons in self.cases():
            with self.subTest(case=label):
                item = self.direct(self.NOW, row=approved_row(**options))
                self.assertIsInstance(item, dict, 'one item per task (M19) ' + MARK)
                self.assertEqual(sorted(item['reasons']), sorted(reasons), 'each reason once (M19) ' + MARK)
                self.assertEqual(item['due_at'], direct_due,
                                 'the age must join min(due), not replace the verdict (M41) ' + MARK)

    def test_through_the_public_surfaces(self):
        for label, options, _, public_due, reasons in self.cases():
            for name, items, _spy in self.both(self.NOW, **options):
                with self.subTest(case=label, backend=name):
                    item = self.alert(items, 'one item per task (M19)')
                    self.assertEqual(sorted(item['reasons']), sorted(reasons + ['wait-overdue']),
                                     'each reason once (M19) ' + MARK)
                    self.assertEqual(item['due_at'], public_due,
                                     'not the earliest applicable time (M41) ' + MARK)


class ParityTests(Case):
    NOW = at(hours=25)

    def test_the_same_approval_gives_the_same_item_and_clears_on_both(self):
        overdue = self.predicate()
        found = {}
        for name, items, spy in self.both(self.NOW, named=t.COORD, due=t.iso(at(hours=72))):
            found[name] = self.alert(items, 'parity, %s (M33)' % name)
            [call] = spy.calls
            self.assertEqual(overdue(call.args[0], call.review, self.NOW), (APPROVED + DAY, AGE_DUE),
                             'the predicate differs on %s (M33) %s' % (name, MARK))
            waiting = [wait['expect_by'] for wait in call.waits if wait['overdue'] and wait['page_eligible']]
            self.assertEqual(found[name]['due_at'], min(waiting + [AGE_DUE]))
        self.assertEqual(found['host'], found['in-process'], 'the overdue item differs between backends ' + MARK)
        row = approved_row()
        contribute_again(row, at(hours=1))
        self.quiet(host_items(row, self.NOW), 'a new contribution, host')
        again = {'kind': 'contribution', 'id': 'delivery-2', 'created_at': t.iso(at(hours=1)), 'actor': t.LANE_A,
                 'commit': COMMIT_2, 'base_commit': '2' * 40, 'summary': 'revised'}
        self.quiet(memory_items(approved_row(), self.NOW, state='awaiting-review', extra=[again]),
                   'a new contribution, in process')

    def test_the_in_process_review_gains_only_additive_keys(self):
        row = approved_row()
        backend = memory_backend(row, named=t.COORD, due=t.iso(at(hours=72)))
        [stored] = backend._project_rows('pp')
        review, state, active = backend._memory_task_review(stored)
        self.assertEqual((review.get('workflow_state'), review.get('integration')),
                         ('awaiting-integration', {'fact': 'unknown', 'matches_contribution': False}),
                         'the normalized keys are missing (M33) ' + MARK)
        self.assertEqual(review['contribution'].get('commit'), COMMIT)
        # What every reader had at base stays as it was: the state is still this backend's `approved`.
        self.assertEqual((state, active, review['review_state'], review['pending_requests']),
                         ('approved', [], 'approved', []))
        self.assertEqual({key: review['contribution'][key] for key in ('comment_id', 'timestamp')},
                         {'comment_id': 'delivery', 'timestamp': t.iso(at(minutes=-30))})
        self.assertEqual(review['approval_move'], dict(source='approved', timestamp=t.iso(APPROVED),
                                                       next_actor_id=t.COORD, due_at=t.iso(at(hours=72))))
        backend = memory_backend(row, state='awaiting-review')
        review, _, _ = backend._memory_task_review(backend._project_rows('pp')[0])
        self.assertEqual(review.get('workflow_state'), 'awaiting-review')

    def test_guard_the_owed_and_wake_reads_do_not_change_with_age(self):
        """Guard: the alert is an attention reason only. The wake candidate and the owed snapshot of an
        approval 25 h old are those of the same approval at 23 h."""
        options = dict(named=t.COORD, due=t.iso(at(hours=72)))
        seen = []
        for hours in (23, 25):
            backend = memory_backend(approved_row(**options), **options)
            seen.append((backend.wake_snapshot('pp', at(hours=hours)),
                         backend.owed_snapshot('pp', at(hours=hours), None, t.COORD)))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual([(c['recipient'], c['source'], c['reason']) for c in seen[0][0]['items']],
                         [(t.COORD, 'approved', 'review-verdict')])


class UnavailableApprovalTimeTests(Case):
    def test_no_approval_time_means_no_alert_and_no_contribution_fallback(self):
        overdue = self.predicate()
        now = at(hours=60)
        row = approved_row()
        review = host_review(row)
        self.assertIsNotNone(overdue(row, review, now), 'the control must be overdue ' + MARK)
        stamped = dict(review, contribution=dict(review['contribution'], timestamp=t.iso(at(hours=-1))))
        for label, comments in (
                ('no such comment', [c for c in row['comments'] if c['id'] != 'approved']),
                ('no created_at', [{k: v for k, v in c.items() if k != 'created_at' or c['id'] != 'approved'}
                                   for c in row['comments']]),
                ('not a time', [dict(c, created_at='not-a-time') if c['id'] == 'approved' else c
                                for c in row['comments']]),
                ('a time with no day after it', [dict(c, created_at='9999-12-31T23:59:59Z')
                                                 if c['id'] == 'approved' else c for c in row['comments']])):
            with self.subTest(approval=label):
                self.assertIsNone(overdue(dict(row, comments=comments), stamped, now),
                                  'an age was taken from somewhere else than the approval (M42) ' + MARK)
        self.assertIsNone(overdue(row, {k: v for k, v in stamped.items() if k != 'approval_move'}, now),
                          'no approval move, yet an alert (M42) ' + MARK)
        damaged = dict(row, comments=[dict(c, created_at='not-a-time') if c['id'] == 'approved' else c
                                      for c in row['comments']])
        self.quiet(host_items(damaged, now), 'the host queue, an unreadable approval time (M42)')


class ContractTests(Case):
    def test_the_contract_lists_the_reason_and_its_route(self):
        text = ' '.join((KIT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8').split())
        self.assertIn('`review-start-overdue` and `integration-overdue`.', text,
                      'the documented task reasons do not list the alert ' + MARK)
        self.assertIn('`integration-overdue` is always routed to the coordinator', text)


if __name__ == '__main__':
    unittest.main()
