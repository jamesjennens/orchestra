"""A repeated acquire or self-assignment says "yours" only while it is (kittrial-eu96, slice A).

A takes the merge slot, an owner releases it by force, B takes it, and A sends the same acquire with
the same key: the stored answer said 200 with A as the holder, so two coordinators could both merge.
A repeated assignment of a task to oneself said "assigned to you" in the same way.

An old answer comes back by more than one way, and each way is run here: the idempotency record of the
service (``answered``), the endpoint's journal after an answer that was lost on its way
(``lose_the_answer``), the service's own result store (``lose_it_in_the_service``), the same store when
the idempotency record is gone (``lose_the_record``), and the journal of a host request that carries an
operation identity.

An old answer is judged before anything records a success: a refused repeat leaves no trace of one, and
the key can still get the answer (``RefusedRepeatLeavesNothing``).

The merge gate is judged first (kittrial-5bb.750, D01): a repeat that it refuses reads no slot. The
endpoint runs in this process over the fake bd of ``k750_support``; ``RealStackTests`` needs a real bd.
"""
import contextlib
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import k750_support as k
import test_merge_gate_750 as gate
import http_service
import merge_gate
import test_web_merge_slot as slot_fixture
import web_merge_slot
from http_auth import HttpError

endpoint = k.endpoint
NEEDS_ENDPOINT = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
TASK, OTHER = k.TASK, 'pp-other'
KEY = 'slot-key-0000000001'
FREE = ('You no longer hold the merge slot: nobody holds it now. To acquire it again, send a new acquire '
        'with a new Idempotency-Key.')
HOST_FREE = ('You no longer hold the merge slot: nobody holds it now. To acquire it again, send a new acquire '
             'with a new operation_id.')
OTHER_TASK = 'Already held with different or missing context; inspect before handoff'
TASK_FREE = ('You no longer hold this task: nobody holds it now. To claim it again, send a new claim '
             'with a new Idempotency-Key.')
WAYS = ('answered', 'lose_the_answer', 'lose_it_in_the_service', 'lose_the_record')


def message(reply):
    error = reply.data.get('error') if isinstance(reply.data, dict) else None
    return error.get('message') if isinstance(error, dict) else None


class Rows(k.Native):
    """The fake bd with the two writes of an assignment."""

    def __call__(self, args):
        args = list(args)
        if args[:1] == ['update']:
            self.calls.append(args)
            row = next(row for row in self.rows if row['id'] == args[1])
            row['assignee'] = args[args.index('--assignee') + 1] or None
            return json.dumps([row])
        if args[:2] == ['comments', 'add']:
            self.calls.append(args)
            row = next(row for row in self.rows if row['id'] == args[2])
            row.setdefault('comments', []).append(dict(id='n%d' % len(self.calls), text=args[3], author='assigner',
                                                       created_at='2026-12-26T00:00:00Z'))
            return json.dumps({'id': row['comments'][-1]['id']})
        return super().__call__(args)


@NEEDS_ENDPOINT
class Case(gate.WebCase):
    """Two coordinators and an owner over HTTP."""

    ROUTE = None                                # the canonical route whose answer is lost

    def setUp(self):
        with mock.patch.object(k, 'Native', Rows):
            super().setUp()
        self.review.issue.setdefault('labels', [])
        self.native.rows.append(dict(k.review_fixture.row(OTHER), comments=[], labels=[]))
        self.owner = self.token
        self.one, self.first = self.coordinator('coord-one')
        self.two, self.second = self.coordinator('coord-two')

    def coordinator(self, name):
        uid = self.harness.create_account(self.owner, name, 'coordinator-password-1')
        member = self.harness.request('PUT', '/v1/projects/pp/members/' + uid, {'role': 'coordinator'}, token=self.owner)
        self.assertEqual(200, member.status, member.data)
        return uid, self.harness.login(name, 'coordinator-password-1')[0]

    # -- the ways to an old answer; ``send`` makes the request -----------------------------------
    def answered(self, send):
        answer = send()
        self.assertEqual(200, answer.status, answer.data)

    def lose_the_answer(self, send):
        """Carried out and journaled at the endpoint; the answer does not arrive."""
        backend = self.harness.backend
        run = backend._run

        def lost(action, *args, **options):
            answer = run(action, *args, **options)
            if options.get('route') == self.ROUTE:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return answer
        with mock.patch.object(backend, '_run', lost):
            answer = send()
        self.assertEqual((503, 'uncertain'), (answer.status, answer.data['error']['code']), answer.data)

    def lose_it_in_the_service(self, send):
        """In the service's result store, while the idempotency record says that the outcome is unknown."""
        self.harness.backend.faults[self.ROUTE] = 1
        answer = send()
        self.assertEqual((503, 'uncertain'), (answer.status, answer.data['error']['code']), answer.data)

    def lose_the_record(self, send):
        """Answered; then the idempotency record is lost while the result is still kept."""
        self.answered(send)
        self.records_gone(send)

    def records_gone(self, send):
        service = self.harness.service
        store = service.store.records
        keys = self.records_of(send)
        with service.store.lock:
            for key in keys:
                store.delete('idempotency', key)

    def records_of(self, send):
        """The idempotency records that ``send`` looks up."""
        service, seen = self.harness.service, []

        def looked_up(principal, project, route, key, body_hash, **options):
            seen.append(service._idempotency_key(principal, project, route, key))
            raise HttpError(503, 'unavailable', 'Only looking')
        with mock.patch.object(service, 'idempotency_reserve', looked_up):
            self.assertEqual(503, send().status)
        self.assertEqual(1, len(seen))
        return seen

    def on_each_way(self, body):
        """``body(way)`` on a fresh installation for every way, so that none leans on the one before."""
        for number, way in enumerate(WAYS):
            with self.subTest(way=way):
                if number:
                    self.doCleanups()
                    self.setUp()
                body(getattr(self, way))


class SlotCase(Case):
    ROUTE = 'merge-slot.acquire'

    def take(self, token=None, key=KEY, **body):
        return k.web_acquire(self.harness, token or self.first, key, **body)

    def force(self, holder):
        answer = self.harness.request('POST', '/v1/projects/pp/merge-slot/force-release',
                                      {'expected_holder': holder, 'reason': 'The holder is gone'}, token=self.owner,
                                      key='force-%d' % len(self.native.calls) + '-0000001')
        self.assertEqual(200, answer.status, answer.data)

    def taken_over(self):
        self.force(self.one)
        answer = self.take(self.second, 'slot-key-0000000002', task=OTHER)
        self.assertEqual((200, self.two), (answer.status, answer.data['holder_after']), answer.data)

    def put_context(self, holder, task=TASK, target='main', **head):
        k.coordination.atomic(self.project / k.CONTEXT, dict(holder=holder, task=task, target=target, **head))

    def refused(self, answer, said, status=409):
        self.assertEqual((status, said), (answer.status, message(answer)), answer.data)
        self.assertIsNone(answer.headers.get('x-server-time'))


class RepeatedAcquireTests(SlotCase):
    def test_after_a_take_over_the_repeat_is_refused_as_a_new_acquire_is(self):
        def body(way):
            way(self.take)
            self.taken_over()
            for _ in range(2):                                         # a refusal opens no other way
                self.refused(self.take(), 'The merge slot is held by ' + self.two)
            fresh = self.take(key='slot-key-0000000003')
            self.refused(fresh, 'The merge slot is held by ' + self.two)
            self.assertEqual(self.two, self.native.holder)
        self.on_each_way(body)

    def test_a_slot_nobody_holds_has_a_sentence_of_its_own_and_is_not_taken_again(self):
        def body(way):
            way(self.take)
            self.force(self.one)
            self.reset_counters()
            for _ in range(2):
                self.refused(self.take(), FREE)
            self.assertEqual((0, None), (self.native.takes(), self.native.holder))
            fresh = self.take(key='slot-key-0000000003')
            self.assertEqual((200, self.one), (fresh.status, fresh.data.get('holder_after')), fresh.data)
        self.on_each_way(body)

    def test_the_caller_holds_it_for_another_task(self):
        def body(way):
            way(self.take)
            self.force(self.one)
            again = self.take(key='slot-key-0000000002', task=OTHER)
            self.assertEqual(200, again.status, again.data)
            self.refused(self.take(), OTHER_TASK)
            self.refused(self.take(key='slot-key-0000000003'), OTHER_TASK)
        self.on_each_way(body)

    def test_a_held_slot_whose_task_is_not_recorded_is_refused(self):
        self.answered(self.take)
        (self.project / k.CONTEXT).unlink()
        self.refused(self.take(), OTHER_TASK)

    def test_while_the_caller_holds_it_for_the_task_the_stored_answer_goes_out(self):
        def body(way):
            way(self.take)
            context = self.context_bytes()
            self.reset_counters()
            answer = self.take()
            self.assertEqual((200, self.one, TASK),
                             (answer.status, answer.data.get('holder_after'), answer.data.get('task_id')), answer.data)
            self.assertEqual(answer.data, self.take().data)
            self.assertEqual((0, context), (self.native.takes(), self.context_bytes()))
            self.assertEqual(1, len(self.events()))
        self.on_each_way(body)

    def taken_anew(self, first, anew):
        """The caller holds it for the same task, but not for the acquire that the old answer is about."""
        def body(way):
            way(lambda: self.take(**first))
            self.force(self.one)
            again = self.take(key='slot-key-0000000002', **anew)
            self.assertEqual(200, again.status, again.data)
            self.refused(self.take(**first), OTHER_TASK)
            self.refused(self.take(key='slot-key-0000000003', **first), OTHER_TASK)
            self.assertEqual(again.data, self.take(key='slot-key-0000000002', **anew).data)
        self.on_each_way(body)

    def test_a_slot_taken_anew_for_another_target(self):
        self.taken_anew({}, dict(target='release'))

    def test_a_slot_taken_anew_with_a_head_and_before_without(self):
        self.taken_anew({}, dict(head=k.COMMIT_1))

    def test_a_slot_taken_anew_without_a_head_and_before_with_one(self):
        self.taken_anew(dict(head=k.COMMIT_1), {})

    def test_the_slot_taken_anew_for_the_same_gives_the_stored_answer(self):
        """Head for head without regard to capitals, as the gate pins it."""
        send = lambda: self.take(head=k.COMMIT_1.upper())
        self.answered(send)
        self.force(self.one)
        again = self.take(key='slot-key-0000000002', head=k.COMMIT_1)
        self.assertEqual(200, again.status, again.data)
        self.assertEqual(200, send().status)
        self.put_context(self.one, head=k.COMMIT_2)
        self.refused(send(), OTHER_TASK)

    def test_an_acquire_that_never_arrived_is_carried_out_by_the_repeat(self):
        """After an unknown outcome the first request may never have been made: only a stored answer is judged."""
        backend = self.harness.backend
        run = backend._run

        def never(action, *args, **options):
            if options.get('route') == self.ROUTE:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return run(action, *args, **options)
        with mock.patch.object(backend, '_run', never):
            self.assertEqual(503, self.take().status)
        self.assertIsNone(self.native.holder)
        answer = self.take()
        self.assertEqual((200, self.one, self.one, 1),
                         (answer.status, answer.data.get('holder_after'), self.native.holder, self.native.takes()))

    def test_a_refused_repeat_writes_no_entry_for_the_first_acquire(self):
        """The holder is judged before the outcome is recorded: an acquire whose outcome was unknown gets its
        one ``committed`` entry with the answer that goes out. The key still belongs to its request."""
        def mine():
            return [(event['task_id'], event['actor']) for event in self.events()
                    if event.get('holder_after') == self.one]

        def body(way):
            way(self.take)
            before = [(TASK, self.one)] if way in (self.answered, self.lose_the_record) else []
            self.assertEqual(before, mine())
            self.taken_over()
            for _ in range(2):
                self.assertEqual(409, self.take().status)
                self.assertEqual(before, mine())
            changed = self.take(target='release')
            self.refused(changed, 'Idempotency key reused with a different request payload')
            self.native.holder = self.one
            self.put_context(self.one)
            for _ in range(2):
                self.assertEqual(200, self.take().status)
                self.assertEqual([(TASK, self.one)], mine())
        self.on_each_way(body)

    def test_an_entry_that_cannot_be_saved_leaves_the_outcome_unknown(self):
        self.lose_it_in_the_service(self.take)
        store = self.harness.service.store
        save, failed = store.save, []

        def full(*args, **options):
            if self.events() and not failed:
                failed.append(True)
                raise OSError('no space')
            return save(*args, **options)
        with mock.patch.object(store, 'save', full):
            answer = self.take()
        self.assertEqual((503, 'uncertain'), (answer.status, answer.data['error']['code']), answer.data)
        self.assertIsNone(answer.headers.get('x-server-time'))
        self.assertEqual(200, self.take().status)
        self.assertEqual(1, len(self.events()))


class GateFirstTests(SlotCase):
    """A repeat that the merge gate refuses reads neither the slot nor its context."""

    def test_the_web(self):
        def body(way):
            way(lambda: self.take(head=k.COMMIT_1))
            self.taken_over()
            unheld = list(self.review.issue['comments'])
            self.review.hold(self.contribution)
            context, events = self.context_bytes(), len(self.events())
            self.reset_counters()
            for _ in range(2):
                answer = self.take(head=k.COMMIT_1)
                self.assertEqual(409, answer.status, answer.data)
                self.assertIn('merge-acquire refused for ' + TASK, message(answer))
                self.assertIsNone(answer.headers.get('x-server-time'))
                self.assert_no_slot_io(context)
                self.assertEqual(events, len(self.events()))
            self.review.issue['comments'][:] = unheld                 # the hold ends and the holder has it back
            self.native.holder = self.one
            self.put_context(self.one, head=k.COMMIT_1)
            after = self.take(head=k.COMMIT_1)
            self.assertEqual((200, self.one), (after.status, after.data.get('holder_after')), after.data)
        self.on_each_way(body)

    def test_the_gate_is_asked_once_and_then_the_slot(self):
        """Only the endpoint's journal costs a second question: the endpoint asks the gate before it looks
        whether the acquire was made already, and the slot has to be read in one step with a yes of the gate."""
        decide, snapshot, asked = merge_gate.decide, web_merge_slot.snapshot, []

        def gate_asked(*args, **options):
            asked.append('gate')
            return decide(*args, **options)

        def slot_read(*args, **options):
            asked.append('slot')
            return snapshot(*args, **options)

        def body(way):
            way(self.take)
            del asked[:]
            with mock.patch.object(merge_gate, 'decide', gate_asked), mock.patch.object(web_merge_slot, 'snapshot', slot_read):
                self.assertEqual(200, self.take().status)
            self.assertEqual((['gate'] if way == self.lose_the_answer else []) + ['gate', 'slot'], asked)
        self.on_each_way(body)

    def test_the_backend_alone_judges_an_old_answer_itself(self):
        """A caller of the backend that does not say that it judges gets no unjudged answer."""
        self.answered(self.take)
        service, backend = self.harness.service, self.harness.backend
        principal = service.authenticate(self.first)
        payload = dict(task_id=TASK, target='main', actor=service.bind_actor(principal, None))
        sent = []
        invoke = backend.invoke

        def seen(*args, **options):
            sent.append((args, {name: value for name, value in options.items() if name != 'judged_by_caller'}))
            return invoke(*args, **options)
        self.records_gone(self.take)
        with mock.patch.object(backend, 'invoke', seen):
            self.assertEqual(200, self.take().status)
        (args, options), = sent
        self.assertEqual(payload, args[3])
        self.native.holder = self.two
        with self.assertRaises(HttpError) as refusal:
            invoke(*args, **options)
        self.assertEqual((409, 'The merge slot is held by ' + self.two), (refusal.exception.status, refusal.exception.message))

    def test_the_host(self):
        self.assertEqual(0, self.host(operation_id='host-op', head=k.COMMIT_1)['returncode'])
        self.native.holder = 'somebody'
        self.review.hold(self.contribution)
        context = self.context_bytes()
        self.reset_counters()
        answer = self.host(operation_id='host-op', head=k.COMMIT_1)
        self.assert_marked(answer, 'held')
        self.assert_no_slot_io(context)

    def test_the_slot_is_read_under_the_project_lock(self):
        self.answered(self.take)
        held = []
        snapshot = web_merge_slot.snapshot

        def seen(*args, **options):
            held.append(gate.lock_held(self.project))
            return snapshot(*args, **options)
        with mock.patch.object(web_merge_slot, 'snapshot', seen):
            self.assertEqual(200, self.take().status)
        self.assertEqual([True], held)


def unreadable(case):
    """Name, and a context manager under which the slot or its context cannot be read."""
    @contextlib.contextmanager
    def flag(name, value):
        before = getattr(case.native, name)
        setattr(case.native, name, value)
        try:
            yield
        finally:
            setattr(case.native, name, before)

    @contextlib.contextmanager
    def context():
        path = case.project / k.CONTEXT
        before = path.read_bytes()
        path.write_text('{"holder": ')
        try:
            yield
        finally:
            path.write_bytes(before)

    @contextlib.contextmanager
    def failing():
        call = Rows.__call__

        def fails(native, args):
            if list(args)[:2] == ['merge-slot', 'check']:
                raise ValueError('the tracker is away')
            return call(native, args)
        with mock.patch.object(Rows, '__call__', fails):
            yield
    return (('no slot', flag('slot_exists', False)), ('a damaged slot', flag('slot_damaged', True)),
            ('a damaged context', context()), ('the read fails', failing()))


class UnreadableSlotTests(SlotCase):
    def test_the_web(self):
        def body(way):
            for number, (name, broken) in enumerate(unreadable(self)):
                with self.subTest(slot=name):
                    if number == 0:
                        way(self.take)
                    with broken:
                        answer = self.take()
                    self.assertEqual(503, answer.status, answer.data)
                    self.assertIsNone(answer.headers.get('x-server-time'))
            kept = self.take()                                        # the stored answer was not lost by it
            self.assertEqual((200, self.one, 1), (kept.status, kept.data.get('holder_after'), self.native.takes()))
        self.on_each_way(body)

    def test_the_host(self):
        first = self.host(operation_id='host-op')
        self.assertEqual(0, first['returncode'], first)
        for name, broken in unreadable(self):
            with self.subTest(slot=name), broken, self.assertRaises(ValueError) as refused:
                self.host(operation_id='host-op')
            self.assertIs(ValueError, type(refused.exception), name)
        self.assertEqual(first['stdout'], self.host(operation_id='host-op')['stdout'])

    def test_an_endpoint_that_does_not_say_that_the_slot_is_held(self):
        """An affirmative gate decision that says nothing of the slot is no answer to who holds it."""
        self.answered(self.take)

        def silent():
            return {'returncode': 0, 'stderr': '',
                    'stdout': json.dumps({'allowed': True, 'head': None, 'approved_head': None}) + '\n'}
        with gate._endpoint_answering(silent):
            self.assertEqual(503, self.take().status)


@NEEDS_ENDPOINT
class HostTests(gate.GateCase):
    """``coordinate`` with an operation identity: its journal does give a kept answer (ruling 5)."""

    def setUp(self):
        super().setUp()
        self.native.rows.append(dict(k.review_fixture.row(OTHER), comments=[], labels=[]))
        self.first = self.host(operation_id='host-op')
        self.assertTrue(json.loads(self.first['stdout'])['acquired'], self.first)

    def again(self):
        return self.host(operation_id='host-op')

    def test_the_journal_does_give_a_kept_answer(self):
        self.native.calls.clear()
        again = self.again()
        self.assertEqual((True, self.first['stdout']), (again.get('replayed'), again['stdout']))
        self.assertEqual(0, self.native.takes())

    def test_after_a_take_over_the_repeat_is_answered_as_a_new_acquire_is(self):
        self.native.holder = 'somebody'
        k.coordination.atomic(self.project / k.CONTEXT, {'holder': 'somebody', 'task': OTHER, 'target': 'main'})
        again, fresh = self.again(), self.host(operation_id='host-new')
        self.assertEqual({'acquired': False, 'holder': 'somebody'}, json.loads(again['stdout']))
        self.assertEqual((fresh['returncode'], fresh['stdout']), (again['returncode'], again['stdout']))
        self.assertNotIn('replayed', again)
        self.assertNotIn('server_time', again)

    def refused(self, operation_id='host-op'):
        try:
            answer = self.host(operation_id=operation_id)
        except ValueError as error:
            return str(error)
        self.fail('the repeat was answered: %r' % answer)

    def test_a_slot_nobody_holds(self):
        self.native.holder = None
        self.assertEqual(HOST_FREE, self.refused())
        self.assertEqual(HOST_FREE, self.refused())
        self.assertIsNone(self.native.holder)

    def test_the_caller_holds_it_for_another_task(self):
        self.native.holder = None
        self.assertEqual(0, self.host(operation_id='host-other', task=OTHER)['returncode'])
        self.assertEqual(OTHER_TASK, self.refused())
        self.assertEqual(OTHER_TASK, self.refused('host-new'))

    def test_the_caller_holds_it_for_another_target_or_head(self):
        for name, other in (('target', dict(target='release')), ('head', dict(head=k.COMMIT_1))):
            with self.subTest(other=name):
                self.native.holder = None
                self.assertEqual(0, self.host(operation_id='host-' + name, **other)['returncode'])
                self.assertEqual(OTHER_TASK, self.refused())
                self.assertEqual(OTHER_TASK, self.refused('host-new-' + name))
                kept = self.host(operation_id='host-' + name, **other)
                self.assertIs(True, kept.get('replayed'), kept)

    def test_a_long_target_is_compared_whole(self):
        """The host sets no bound for a target; the slot's reading shows the first 160 characters."""
        self.native.holder = None
        long = 'x' * 200
        first = self.host(operation_id='host-long', target=long + 'a')
        try:
            again = self.host(operation_id='host-long', target=long + 'a')
        except ValueError as error:
            self.fail('the holder was refused: %s' % error)
        self.assertEqual(first['stdout'], again['stdout'])
        k.coordination.atomic(self.project / k.CONTEXT, dict(holder='ops', task=TASK, target=long + 'b'))
        with self.assertRaises(ValueError) as refusal:
            self.host(operation_id='host-long', target=long + 'a')
        self.assertEqual(OTHER_TASK, str(refusal.exception))

    def test_a_kept_answer_that_never_said_yours_stays_as_it_is(self):
        self.native.holder = 'somebody'
        kept = self.host(operation_id='host-late')
        self.assertIs(False, json.loads(kept['stdout'])['acquired'])
        self.native.holder = None
        self.assertEqual(kept['stdout'], self.host(operation_id='host-late')['stdout'])


class AssignCase(Case):
    ROUTE = 'tasks.assign'

    def setUp(self):
        super().setUp()
        rows = lambda *_: [dict(row) for row in self.native.rows]
        patched = mock.patch.object(endpoint, '_assignee_export_rows', rows)
        patched.start()
        self.addCleanup(patched.stop)
        backend = self.harness.backend
        runner = backend.runner

        def run(**request):
            if request['action'] == 'bd' and request['args'][:1] == ['show']:
                return dict(returncode=0, stdout=self.native(request['args'][:2] + ['--json']), stderr='')
            return runner(**request)
        backend.runner = run
        self.row['assignee'] = None

    @property
    def row(self):
        return next(row for row in self.native.rows if row['id'] == OTHER)

    def assign(self, to=None, token=None, key='assign-key-000000001', expected=None):
        return self.harness.request('POST', '/v1/projects/pp/tasks/%s/assign' % OTHER,
                                    {'expected_assignee': expected, 'assignee': to or self.one, 'reason': 'Next slice',
                                     'allow_pending_review': False, 'allow_held_slot': True},
                                    token=token or self.first, key=key)

    def given_away(self):
        answer = self.assign(self.two, self.owner, 'assign-key-000000002', expected=self.row['assignee'])
        self.assertEqual((200, self.two), (answer.status, self.row['assignee']), answer.data)


class SelfAssignmentTests(AssignCase):
    def test_after_the_task_was_given_away_the_repeat_is_refused_as_a_repeated_claim_is(self):
        def body(way):
            way(self.assign)
            self.given_away()
            for _ in range(2):
                answer = self.assign()
                self.assertEqual((409, 'Task is already claimed by coord-two'), (answer.status, message(answer)), answer.data)
                self.assertEqual({'held_by': self.two}, answer.data['error']['detail'])
                self.assertIsNone(answer.headers.get('x-server-time'))
            self.assertEqual(self.two, self.row['assignee'])
        self.on_each_way(body)

    def test_a_task_nobody_holds_now(self):
        def body(way):
            way(self.assign)
            self.row['assignee'] = None
            answer = self.assign()
            self.assertEqual((409, TASK_FREE), (answer.status, message(answer)), answer.data)
            self.assertIsNone(self.row['assignee'])
        self.on_each_way(body)

    def test_a_task_that_cannot_be_read_is_an_error(self):
        def body(way):
            way(self.assign)

            def unread(*_args):
                raise self.harness.backend._unread()
            with mock.patch.object(self.harness.backend, 'get_task', unread):
                self.assertEqual(503, self.assign().status)
            kept = self.assign()
            self.assertEqual((200, self.one), (kept.status, kept.data.get('assignee')), kept.data)
        self.on_each_way(body)

    def test_while_the_caller_holds_it_the_stored_answer_goes_out(self):
        def body(way):
            way(self.assign)
            self.row['status'] = 'closed'                             # closed or not, as a claim
            writes = len([call for call in self.native.calls if call[0] in ('update', 'comments')])
            answer = self.assign()
            self.assertEqual((200, self.one), (answer.status, answer.data.get('assignee')), answer.data)
            self.assertEqual(writes, len([call for call in self.native.calls if call[0] in ('update', 'comments')]))
        self.on_each_way(body)

    def test_oneself_by_display_name_is_oneself(self):
        """The name of the request is resolved at the write; the stored answer says who it was."""
        answer = self.assign('coord-one')
        self.assertEqual((200, self.one), (answer.status, answer.data.get('assignee')), answer.data)
        self.given_away()
        self.assertEqual(409, self.assign('coord-one').status)

    def test_a_sub_label_of_the_caller_is_the_caller_and_is_compared_exactly(self):
        night = self.one + '/night'
        rosters = endpoint._assignment_rosters

        def with_the_label(*args, **options):
            entries, eligible = rosters(*args, **options)
            return entries, eligible + [dict(actor=night, name=night, kind='session')]
        self.row['comments'] = [dict(id='c1', text='Seen', author=night, created_at='2026-12-25T00:00:00Z')]
        with mock.patch.object(endpoint, '_assignment_rosters', with_the_label):
            first = self.assign(night)
        self.assertEqual((200, night), (first.status, self.row['assignee']), first.data)
        self.assertEqual((200, first.data), (self.assign(night).status, self.assign(night).data))
        self.row['assignee'] = self.one
        self.assertEqual(409, self.assign(night).status)
        self.given_away()
        self.assertEqual(409, self.assign(night).status)

    def test_an_assignment_to_somebody_else_is_answered_as_before(self):
        def body(way):
            send = lambda: self.assign(self.two)
            way(send)
            self.assertEqual(self.two, self.row['assignee'])
            back = self.assign(self.one, self.owner, 'assign-key-000000002', expected=self.two)
            self.assertEqual(200, back.status, back.data)
            for holder in (self.one, None):
                self.row['assignee'] = holder
                answer = send()
                self.assertEqual((200, self.two), (answer.status, answer.data.get('assignee')
                                                   if isinstance(answer.data, dict) else None), answer.data)
                self.assertEqual(holder, self.row['assignee'])
        self.on_each_way(body)

    def test_an_unassignment_is_answered_as_before(self):
        self.row['assignee'] = self.one
        body = {'expected_assignee': self.one, 'assignee': None, 'reason': 'Back', 'allow_pending_review': False,
                'allow_held_slot': True}

        def send():
            return self.harness.request('POST', '/v1/projects/pp/tasks/%s/assign' % OTHER, body, token=self.first,
                                        key='assign-key-000000001')
        first = send()
        self.assertEqual((200, None), (first.status, self.row['assignee']), first.data)
        self.row['assignee'] = self.two
        self.assertEqual((200, first.data), (send().status, send().data))


class RefusedRepeatLeavesNothing:
    """After each kind of refusal the service is as it was, and the holder still gets the answer.

    The caller is an agent with the coordinator grant: only for an agent the service keeps the time of its last
    write. ``send`` is the request, ``shapes`` the refusals, ``back`` gives the holder back what it had.
    """

    def setUp(self):
        super().setUp()
        made = self.harness.request('POST', '/v1/agents', dict(
            name='merge-bee', tool='cli', model='test', machine='desk', working_directory='/work', projects=['pp'],
            claim_limit=50), token=self.owner)
        self.assertEqual(201, made.status, made.data)
        self.one, self.first = made.data['agent']['id'], made.data['credential']['secret']
        grant = self.harness.request('PUT', '/v1/projects/pp/agents/%s/coordinator' % self.one, {}, token=self.owner)
        self.assertEqual(200, grant.status, grant.data)
        read = mock.patch.object(self.harness.backend, 'agent_tasks', lambda *_: dict(complete=True, tasks=[]))
        read.start()
        self.addCleanup(read.stop)

    def watch(self):
        """A wake request for the task that waits for its first write, and no write of an agent so far."""
        service = self.harness.service
        service.state['wake_requests'] = {'wake-1': dict(
            id='wake-1', project='pp', recipient=self.one, task=OTHER, note=None, state='accepted', created_at=1.0,
            accepted_at=1.0, attempts=1)}
        service.__dict__.pop('_agent_last_write_at', None)

    def traces(self):
        service = self.harness.service
        return {'audit': copy.deepcopy(service.state['audit']), 'wakes': copy.deepcopy(service.state['wake_requests']),
                'last write': dict(service.__dict__.get('_agent_last_write_at') or {})}

    def key_state(self):
        digest, = self.records_of(self.send)
        record = self.harness.service.store.records.get('idempotency', digest)
        return record and record['state']

    def leaves_nothing(self, shape):
        change, refusal = self.shapes()[shape]

        def body(way):
            way(self.send)
            self.watch()
            with change():
                before = self.traces()
                for _ in range(2):
                    answer = self.send()
                    refusal(answer)
                    self.assertIsNone(answer.headers.get('x-server-time'))
                    self.assertEqual(before, self.traces())
                    self.assertEqual('committed' if way == self.answered else 'unknown', self.key_state())
            self.back()
            after = self.send()
            self.assertEqual((200, self.one), (after.status, self.yours(after)), after.data)
            self.assertIsNotNone(after.headers.get('x-server-time'))
            self.assertEqual('committed', self.key_state())
            if way != self.answered:                                  # the other side: this one leaves what they must not
                self.assertEqual([self.one], list(self.traces()['last write']))
                self.assertEqual(self.WAKES, 'first_write_at' in self.traces()['wakes']['wake-1'])
            done = [entry for entry in self.traces()['audit'] if entry['action'] == self.ROUTE
                    and entry['outcome'] == 'committed']
            self.assertEqual(self.entries(way), len(done))
        self.on_each_way(body)

    def test_somebody_else_holds_it(self):
        self.leaves_nothing('somebody else')

    def test_nobody_holds_it(self):
        self.leaves_nothing('nobody')

    def test_it_cannot_be_read(self):
        self.leaves_nothing('unreadable')


class RefusedAcquireLeavesNothingTests(RefusedRepeatLeavesNothing, SlotCase):
    WAKES = False                               # an acquire is no activity on a task

    def send(self):
        return self.take()

    def yours(self, answer):
        return answer.data.get('holder_after')

    def entries(self, way):
        return 1

    def back(self):
        self.native.holder, self.native.slot_damaged = self.one, False
        self.put_context(self.one)

    def shapes(self):
        @contextlib.contextmanager
        def held(holder, **context):
            self.native.holder = holder
            self.put_context(holder or self.one, **context)
            yield

        @contextlib.contextmanager
        def damaged():
            self.native.slot_damaged = True
            yield
        said = lambda text: lambda answer: self.assertEqual((409, text), (answer.status, message(answer)), answer.data)
        return {'somebody else': (lambda: held(self.two, task=OTHER), lambda a: said('The merge slot is held by ' + self.two)(a)),
                'nobody': (lambda: held(None), said(FREE)),
                'another task': (lambda: held(self.one, task=OTHER), said(OTHER_TASK)),
                'another target': (lambda: held(self.one, target='release'), said(OTHER_TASK)),
                'another head': (lambda: held(self.one, head=k.COMMIT_1), said(OTHER_TASK)),
                'unreadable': (damaged, lambda answer: self.assertEqual(503, answer.status, answer.data))}

    def test_held_for_another_task(self):
        self.leaves_nothing('another task')

    def test_held_for_another_target(self):
        self.leaves_nothing('another target')

    def test_held_for_another_head(self):
        self.leaves_nothing('another head')

    def test_a_route_that_does_not_ask_is_not_judged_after_its_write(self):
        """``check_kept_answer`` is off unless a route sets it (kittrial-xdik)."""
        mutate = http_service.ApiHandler._mutate_unlocked

        def as_others(handler, *args, **options):
            options.pop('check_kept_answer', None)
            return mutate(handler, *args, **options)
        backend = self.harness.backend
        self.lose_it_in_the_service(self.send)
        with mock.patch.object(http_service.ApiHandler, '_mutate_unlocked', as_others), \
                mock.patch.object(backend, 'merge_acquire_replay_guard', wraps=backend.merge_acquire_replay_guard) as judged:
            self.send()
        self.assertEqual(0, judged.call_count)


class RefusedAssignmentLeavesNothingTests(RefusedRepeatLeavesNothing, AssignCase):
    WAKES = True

    def send(self):
        return self.assign()

    def yours(self, answer):
        return answer.data.get('assignee')

    def entries(self, way):
        return 1                                            # found by its operation identity

    def back(self):
        self.row['assignee'] = self.one

    def shapes(self):
        @contextlib.contextmanager
        def held(holder):
            self.row['assignee'] = holder
            yield

        @contextlib.contextmanager
        def unreadable():
            """From the write on; the read before it is that of a new assignment to oneself."""
            backend = self.harness.backend
            invoke, get_task, sent = backend.invoke, backend.get_task, []

            def invoked(*args, **options):
                answer = invoke(*args, **options)
                sent.append(True)
                return answer

            def read(*args):
                if sent or committed:
                    sent.clear()                              # the next request reads before its write again
                    raise backend._unread()
                return get_task(*args)
            committed = self.key_state() == 'committed'
            with mock.patch.object(backend, 'invoke', invoked), mock.patch.object(backend, 'get_task', read):
                yield
        return {'somebody else': (lambda: held(self.two), lambda answer: self.assertEqual(
                    (409, 'Task is already claimed by coord-two'), (answer.status, message(answer)), answer.data)),
                'nobody': (lambda: held(None), lambda answer: self.assertEqual(
                    (409, TASK_FREE), (answer.status, message(answer)), answer.data)),
                'unreadable': (unreadable, lambda answer: self.assertEqual(503, answer.status, answer.data))}

    def test_the_limit_of_a_new_assignment_does_not_refuse_the_holder(self):
        """The one check of a new assignment to oneself that runs before the kept answer is found."""
        def body(way):
            way(self.send)

            def unread(*_args):
                raise self.harness.backend._unread()
            with mock.patch.object(self.harness.backend, 'agent_tasks', unread):
                answer = self.send()
            self.assertEqual((200, self.one), (answer.status, self.yours(answer)), answer.data)
        self.on_each_way(body)


class RealStackTests(slot_fixture.NativeWebSlotTests):
    """The sequence of the finding on the real web service, the real endpoint and a real bd."""

    def people(self):
        harness, owner = self.web()
        found = []
        for name in ('coord-one', 'coord-two'):
            uid = harness.create_account(owner, name, 'coordinator-password-1')
            member = harness.request('PUT', '/v1/projects/pp/members/' + uid, {'role': 'coordinator'}, token=owner)
            self.assertEqual(200, member.status, member.data)
            found.append((uid, harness.login(name, 'coordinator-password-1')[0]))
        return harness, owner, found

    @contextlib.contextmanager
    def losing(self, harness, route, lost):
        run = harness.backend._run

        def losing(action, *args, **options):
            answer = run(action, *args, **options)
            if lost and options.get('route') == route:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return answer
        with mock.patch.object(harness.backend, '_run', losing):
            yield

    def test_the_repeated_acquire_follows_the_holder(self):
        harness, owner, ((one, first), (two, second)) = self.people()
        for lost in (False, True):
            with self.subTest(outcome_unknown=lost):
                mine, theirs = self.task('mine'), self.task('theirs')
                body, key = {'task_id': mine, 'target': 'main'}, 'real-slot-key-%d' % lost
                send = lambda: self.request(harness, first, 'acquire', body, key=key)
                with self.losing(harness, 'merge-slot.acquire', lost):
                    answer = send()
                self.assertEqual(503 if lost else 200, answer.status, answer.data)
                kept = send()
                self.assertEqual((200, one), (kept.status, kept.data.get('holder_after')), kept.data)
                freed = self.request(harness, owner, 'force-release', {'expected_holder': one, 'reason': 'Gone'},
                                     key=key + '-force')
                self.assertEqual(200, freed.status, freed.data)
                free = send()
                self.assertEqual((409, FREE), (free.status, message(free)), free.data)
                taken = self.request(harness, second, 'acquire', {'task_id': theirs, 'target': 'main'}, key=key + '-two')
                self.assertEqual((200, two), (taken.status, taken.data.get('holder_after')), taken.data)
                refused = send()
                fresh = self.request(harness, first, 'acquire', body, key=key + '-new')
                self.assertEqual((409, 'The merge slot is held by ' + two), (refused.status, message(refused)), refused.data)
                self.assertEqual((fresh.status, message(fresh)), (refused.status, message(refused)))
                self.assertEqual(two, self.request(harness, owner, 'read').data.get('holder'))
                self.assertEqual(200, self.request(harness, second, 'release', {}, key=key + '-free').status)

    def test_the_repeated_self_assignment_follows_the_holder(self):
        harness, owner, ((one, first), (two, _second)) = self.people()

        def assign(token, task, expected, to, key):
            return harness.request('POST', '/v1/projects/pp/tasks/%s/assign' % task,
                                   {'expected_assignee': expected, 'assignee': to, 'reason': 'Next slice',
                                    'allow_pending_review': False, 'allow_held_slot': True}, token=token, key=key)
        for lost in (False, True):
            with self.subTest(outcome_unknown=lost):
                task, key = self.task('to oneself'), 'real-assign-key-%d' % lost
                send = lambda: assign(first, task, None, one, key)
                with self.losing(harness, 'tasks.assign', lost):
                    answer = send()
                self.assertEqual(503 if lost else 200, answer.status, answer.data)
                kept = send()
                self.assertEqual((200, one), (kept.status, kept.data.get('assignee')), kept.data)
                self.assertEqual(200, assign(owner, task, one, two, key + '-two').status)
                refused = send()
                self.assertEqual((409, 'Task is already claimed by coord-two'), (refused.status, message(refused)), refused.data)

    def test_the_host_repeat_follows_the_holder(self):
        task = self.task('host')

        def send(operation_id):
            return slot_fixture.fixture.endpoint.execute(self.root, {
                'project': 'pp', 'actor': 'ops', 'action': 'coordinate', 'attachments': {}, 'operation_id': operation_id,
                'args': [json.dumps({'operation': 'merge-acquire', 'task': task, 'target': 'main'})]})
        first = send('real-host-op')
        self.assertTrue(json.loads(first['stdout'])['acquired'], first)
        self.assertEqual(first['stdout'], send('real-host-op')['stdout'])
        self.coordinate('ops', 'merge-release')
        with self.assertRaises(ValueError) as free:
            send('real-host-op')
        self.assertEqual(HOST_FREE, str(free.exception))
        self.coordinate('w1', 'merge-acquire', task, 'main')
        self.assertEqual({'acquired': False, 'holder': 'w1'}, json.loads(send('real-host-op')['stdout']))


for _name in dir(slot_fixture.NativeWebSlotTests):                      # its own tests run in its own module
    if _name.startswith('test_') and _name not in RealStackTests.__dict__:
        setattr(RealStackTests, _name, None)


if __name__ == '__main__':
    unittest.main()
