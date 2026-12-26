"""A claim sent again says "yours" only while the caller still holds the task (kittrial-xdik).

A claims a task, the answer is lost, somebody else is given the task, and A sends the same claim
with the same key: the stored answer said 200 with A as the assignee, and two workers worked on
one task. An old answer comes back by more than one way:

* the service's idempotency record of a committed claim (``replay``);
* after an unknown outcome the claim goes to the endpoint again under the same operation identity,
  and the endpoint's journal answers with the envelope it kept;
* the service's own result store answers under that identity, also when the idempotency record is gone.

Each reads the holder at the moment of the repeat. The classes run against the strict stub, whose
journal is the endpoint's own (``http_authority.run_guarded``); ``RealStackTests`` needs a real bd.
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import http_service
import test_claim_held as held
import test_http_review_fixes as fixes
from http_auth import HttpError

message = held.message
KEY = 'claim-key-0000000001'
NOBODY = ('You no longer hold this task: nobody holds it now. To claim it again, send a new claim '
          'with a new Idempotency-Key.')


class Case(held.Members, fixes.EndpointCase):
    def setUp(self):
        super().setUp()
        alex, project = self.setup_project()
        self.tokens = {'alex': alex}
        self.ids = {'alex': self.request('GET', '/v1/sessions/current', token=alex).data['user']['id']}
        self.members(project)
        self.casey, self.drew = self.ids['casey'], self.ids['drew']
        self.task = self.new('one')

    def put(self, **fields):
        """The row as a write on the host route leaves it; a None takes the field off it."""
        path = self.canonical_root / 'canonical.json'
        state = json.loads(path.read_text(encoding='utf-8'))
        row = next(row for row in state['rows'] if row['id'] == self.task)
        for name, value in fields.items():
            row.pop(name, None) if value is None else row.update({name: value})
        path.write_text(json.dumps(state), encoding='utf-8')

    def first(self):
        answer = self.claim('casey', self.task, key=KEY)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(self.casey, answer.data[0]['assignee'])
        return answer

    def again(self):
        return self.claim('casey', self.task, key=KEY)

    def lose_the_answer(self):
        """The claim is carried out and journaled at the endpoint, and its answer does not arrive."""
        run = self.backend._run

        def lost(action, project, actor, args, *rest, **options):
            answer = run(action, project, actor, args, *rest, **options)
            if '--claim' in args:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return answer
        with mock.patch.object(self.backend, '_run', lost):
            answer = self.claim('casey', self.task, key=KEY)
        self.assertEqual((503, 'uncertain'), (answer.status, answer.data['error']['code']), answer.data)
        self.assertEqual(('in_progress', self.casey), self.held(self.task))

    def lose_it_in_the_service(self):
        """The claim's result is in the service's result store, and its idempotency record says unknown."""
        self.backend.faults['tasks.claim'] = 1
        answer = self.claim('casey', self.task, key=KEY)
        self.assertEqual((503, 'uncertain'), (answer.status, answer.data['error']['code']), answer.data)
        self.assertEqual(('in_progress', self.casey), self.held(self.task))

    def lose_the_record(self):
        """The claim was answered, and its idempotency record is gone while the result is still kept."""
        self.first()
        forgotten = []
        delete = self.store.records.delete
        reserve = self.service.idempotency_reserve

        def gone(principal, project, route, key, body_hash, **options):
            if route.startswith('tasks.claim ') and not forgotten:
                forgotten.append(key)
                delete('idempotency', self.service._idempotency_key(principal, project, route, key))
            return reserve(principal, project, route, key, body_hash, **options)
        patched = mock.patch.object(self.service, 'idempotency_reserve', gone)
        patched.start()
        self.addCleanup(patched.stop)

    def refused_as_held(self, answer, holder, name):
        self.assertEqual((409, 'conflict', 'Task is already claimed by %s' % name),
                         (answer.status, (answer.data.get('error') or {}).get('code') if isinstance(answer.data, dict)
                          else answer.data, message(answer)))
        self.assertEqual({'held_by': holder}, answer.data['error']['detail'])
        self.assertIsNone(answer.headers.get('x-server-time'))

    def refused_as_nobodys(self, answer):
        self.assertEqual((409, NOBODY), (answer.status, message(answer)), answer.data)
        self.assertEqual('conflict', answer.data['error']['code'])
        self.assertIsNone(answer.headers.get('x-server-time'))


class CommittedReplayTests(Case):
    """The way through the idempotency record of a committed claim."""

    def test_after_a_take_over_the_repeat_is_refused_as_a_claim_with_a_new_key_is(self):
        self.first()
        self.put(assignee=self.drew)
        repeat = self.again()
        self.refused_as_held(repeat, self.drew, 'drew')
        fresh = self.claim('casey', self.task, key='claim-key-0000000002')
        self.assertEqual((fresh.status, message(fresh), fresh.data['error']['detail']),
                         (repeat.status, message(repeat), repeat.data['error']['detail']))
        self.refused_as_held(self.again(), self.drew, 'drew')             # and once more
        self.assertEqual(('in_progress', self.drew), self.held(self.task))

    def test_a_holder_that_is_not_an_actor_label_is_not_named(self):
        self.first()
        self.put(assignee='Some Body')
        repeat, fresh = self.again(), self.claim('casey', self.task, key='claim-key-0000000002')
        self.assertEqual((409, 'Task is already claimed', {'held_by': None}),
                         (repeat.status, message(repeat), (repeat.data['error'] if isinstance(repeat.data, dict)
                                                           else {}).get('detail')))
        self.assertEqual((fresh.status, message(fresh), fresh.data['error']['detail']),
                         (repeat.status, message(repeat), repeat.data['error']['detail']))

    def test_a_sub_label_of_the_caller_is_another_holder(self):
        """As the tracker's own claim judges it: the holder is the exact name."""
        self.first()
        self.put(assignee=self.casey + '/night')
        self.assertEqual(409, self.claim('casey', self.task, key='claim-key-0000000002').status)
        self.assertEqual(409, self.again().status)

    def test_a_task_nobody_holds_now_has_a_sentence_of_its_own(self):
        for shape in ({'assignee': None, 'status': 'open'}, {'assignee': '', 'status': 'in_progress'}):
            with self.subTest(row=shape):
                self.task = self.new('free again')
                self.first()
                self.put(**shape)
                self.refused_as_nobodys(self.again())
        self.put(assignee=None, status='open')
        self.assertEqual(200, self.claim('casey', self.task, key='claim-key-0000000002').status)

    def test_the_holder_is_read_after_the_key_was_looked_up(self):
        """A take-over that lands while the repeat is on its way counts too: the row the route read at
        its start is no answer to who holds the task now."""
        self.first()
        reserve = self.service.idempotency_reserve

        def then_taken_over(*args, **options):
            found = reserve(*args, **options)
            self.put(assignee=self.drew)
            return found
        with mock.patch.object(self.service, 'idempotency_reserve', then_taken_over):
            repeat = self.again()
        self.refused_as_held(repeat, self.drew, 'drew')

    def test_a_task_that_cannot_be_read_is_an_error(self):
        first = self.first()
        get_task = self.backend.get_task

        def unread(*_args):
            raise http_service.EndpointBackend._unread()
        for name, second in (('the read fails', unread), ('no row', lambda *_: {}), ('nothing', lambda *_: None),
                             ('no id', lambda *_: {'assignee': self.casey}),
                             ('a holder that is no text', lambda *_: {'id': self.task, 'assignee': [self.casey]})):
            with self.subTest(read=name):
                reads = []

                def read(*args):
                    # The route's own read at its start succeeds; the one of the holder does not.
                    reads.append(args)
                    return get_task(*args) if len(reads) == 1 else second(*args)
                with mock.patch.object(self.backend, 'get_task', read):
                    repeat = self.again()
                self.assertEqual((503, 'unavailable'), (repeat.status, (repeat.data.get('error') or {}).get('code')
                                                        if isinstance(repeat.data, dict) else None), repeat.data)
                self.assertEqual(2, len(reads))
        # The stored answer was not lost by it.
        after = self.again()
        self.assertEqual((200, first.data), (after.status, after.data))

    def test_while_the_caller_holds_it_the_stored_answer_goes_out_and_nothing_is_written(self):
        first = self.first()
        self.put(title='another title')                                 # the answer is the stored one, not a new read
        path = self.canonical_root / 'canonical.json'
        before = path.read_bytes()
        with mock.patch.object(self.backend, '_run', wraps=self.backend._run) as asked, \
                mock.patch.object(self.backend, 'invoke', wraps=self.backend.invoke) as invoked:
            repeat = self.again()
        self.assertEqual((200, first.data), (repeat.status, repeat.data))
        self.assertEqual(first.headers.get('x-server-time'), repeat.headers.get('x-server-time'))
        self.assertEqual([], invoked.call_args_list)
        self.assertEqual({'show'}, {call.args[3][0] for call in asked.call_args_list})
        self.assertEqual(before, path.read_bytes())

    def test_a_task_closed_by_now_that_the_caller_holds_gives_the_stored_answer(self):
        first = self.first()
        self.put(status='closed')
        repeat = self.again()
        self.assertEqual((200, first.data), (repeat.status, repeat.data))

    def test_a_task_closed_by_now_that_somebody_else_holds_does_not(self):
        self.first()
        self.put(status='closed', assignee=self.drew)
        self.refused_as_held(self.again(), self.drew, 'drew')

    def test_authority_is_checked_before_the_holder(self):
        self.first()
        self.put(assignee=self.drew)
        removed = self.request('DELETE', '/v1/projects/%s/members/%s' % (self.pid, self.casey), token=self.tokens['alex'])
        self.assertLess(removed.status, 300, removed.data)
        repeat = self.again()
        self.assertIn(repeat.status, (403, 404), repeat.data)
        self.assertNotIn(self.drew, json.dumps(repeat.data))

    def test_a_worker_credential_is_judged_by_the_name_it_claimed_under(self):
        secret = self.issue_credential(self.tokens['alex'], self.pid, label='w', actor='worker-a')['secret']

        def send():
            return self.request('POST', '%s/%s/claim' % (self.tasks, self.task), {'actor': 'worker-a/night'},
                                token=secret, key=KEY)
        first = send()
        self.assertEqual(200, first.status, first.data)
        self.assertEqual((200, first.data), (send().status, send().data))
        self.put(assignee='worker-a')
        self.refused_as_held(send(), 'worker-a', 'worker-a')


class UnknownOutcomeTests(Case):
    """The ways round the committed record: the endpoint's journal and the service's result store."""

    WAYS = ('lose_the_answer', 'lose_it_in_the_service', 'lose_the_record')

    def lose(self, way):
        self.task = self.new(way)
        getattr(self, way)()

    def test_the_journal_does_give_an_old_answer(self):
        """Ruling 5's question, shown: what comes back is the endpoint's kept envelope, not a new claim."""
        self.lose_the_answer()
        self.put(title='another title')
        envelopes = []
        checked = http_service.EndpointBackend._checked.__func__

        def seen(cls, reply, *args, **options):
            envelopes.append(reply)
            return checked(cls, reply, *args, **options)
        with mock.patch.object(http_service.EndpointBackend, '_checked', classmethod(seen)):
            repeat = self.again()
        self.assertEqual((200, 'one'), (repeat.status, repeat.data[0]['title']), repeat.data)
        self.assertEqual(1, sum(1 for reply in envelopes if reply.get('replayed') is True))

    def test_after_a_take_over_the_repeat_is_refused(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.lose(way)
                self.put(assignee=self.drew)
                self.refused_as_held(self.again(), self.drew, 'drew')
                self.refused_as_held(self.again(), self.drew, 'drew')         # the refusal opened no other way
                self.assertEqual(('in_progress', self.drew), self.held(self.task))

    def test_a_task_nobody_holds_now_is_refused_and_not_claimed_again(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.lose(way)
                self.put(assignee=None, status='open')
                self.refused_as_nobodys(self.again())
                self.assertEqual(('open', None), self.held(self.task))

    def test_a_task_that_cannot_be_read_is_an_error(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.lose(way)
                invoke, get_task = self.backend.invoke, self.backend.get_task
                sent = []

                def invoked(*args, **options):
                    answer = invoke(*args, **options)
                    sent.append(args)
                    return answer

                def read(*args):
                    if sent:
                        raise http_service.EndpointBackend._unread()
                    return get_task(*args)
                with mock.patch.object(self.backend, 'invoke', invoked), mock.patch.object(self.backend, 'get_task', read):
                    repeat = self.again()
                self.assertEqual((503, 1), (repeat.status, len(sent)), repeat.data)
                after = self.again()
                self.assertEqual((200, self.casey), (after.status, after.data[0]['assignee'] if after.status == 200 else None))

    def test_while_the_caller_holds_it_the_stored_answer_goes_out_and_nothing_is_written(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.lose(way)
                self.put(title='another title')
                path = self.canonical_root / 'canonical.json'
                before = path.read_bytes()
                repeat = self.again()
                self.assertEqual((200, way), (repeat.status, repeat.data[0]['title'] if repeat.status == 200 else None))
                self.assertEqual(before, path.read_bytes())

    def test_a_claim_that_never_arrived_is_carried_out_by_the_repeat(self):
        """After an unknown outcome a first claim can also be one that was never made: then the repeat is
        the claim, and only an answer that was stored is judged by the holder."""
        run = self.backend._run

        def never(action, project, actor, args, *rest, **options):
            if '--claim' in args:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return run(action, project, actor, args, *rest, **options)
        with mock.patch.object(self.backend, '_run', never):
            self.assertEqual(503, self.claim('casey', self.task, key=KEY).status)
        self.assertEqual(('open', None), self.held(self.task))
        with mock.patch.object(self.backend, 'get_task', wraps=self.backend.get_task) as reads:
            repeat = self.again()
        self.assertEqual((200, self.casey), (repeat.status, repeat.data[0]['assignee']), repeat.data)
        self.assertEqual(2, reads.call_count)                          # the two before the write, none after it
        self.assertEqual(('in_progress', self.casey), self.held(self.task))


class InProcessTests(held.Members, fixes.Harness):
    """The backend of the tests and the local preview keeps its results itself, and follows the same rule."""

    def test_the_repeat_follows_the_holder(self):
        self.members(self.create_project(self.admin_token(), 'Alpha'))
        for lost in (False, True):
            with self.subTest(outcome_unknown=lost):
                task = self.new('lost' if lost else 'answered')
                if lost:
                    self.backend.faults['tasks.claim'] = 1
                self.assertEqual(503 if lost else 200, self.claim('casey', task, key=KEY).status)
                row = self.backend._task(self.pid, task)
                kept = self.claim('casey', task, key=KEY)
                self.assertEqual((200, self.ids['casey']), (kept.status, kept.data.get('assignee')), kept.data)
                row['assignee'] = self.ids['drew']
                refused = self.claim('casey', task, key=KEY)
                self.assertEqual((409, 'Task is already claimed by drew'), (refused.status, message(refused)), refused.data)
                self.assertEqual({'held_by': self.ids['drew']}, refused.data['error']['detail'])
                row['assignee'] = None
                refused = self.claim('casey', task, key=KEY)
                self.assertEqual((409, NOBODY), (refused.status, message(refused)), refused.data)


class RealStackTests(held.RealStackTests):
    """The sequence of the finding on the real web service, the real endpoint and a real bd."""

    def test_the_repeat_follows_the_holder(self):
        casey, drew = self.ids['casey'], self.ids['drew']
        for lost in (False, True):
            with self.subTest(outcome_unknown=lost):
                task = self.new('lost' if lost else 'answered')
                run = self.backend._run

                def losing(action, project, actor, args, *rest, **options):
                    answer = run(action, project, actor, args, *rest, **options)
                    if lost and '--claim' in args:
                        raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
                    return answer
                with mock.patch.object(self.backend, '_run', losing):
                    self.assertEqual(503 if lost else 200, self.claim('casey', task, key=KEY).status)
                self.assertEqual(('in_progress', casey), self.bd_row(task))
                kept = self.claim('casey', task, key=KEY)
                self.assertEqual(200, kept.status, kept.data)
                self.assertIn(casey, json.dumps(kept.data))
                self.bd('update', task, '--assignee', drew, '--json')
                refused = self.claim('casey', task, key=KEY)
                self.assertEqual((409, 'Task is already claimed by drew'), (refused.status, message(refused)), refused.data)
                self.assertEqual(drew, refused.data['error']['detail']['held_by'])
                self.assertEqual(('in_progress', drew), self.bd_row(task))
                self.bd('update', task, '--assignee', '', '--status', 'open', '--json')
                refused = self.claim('casey', task, key=KEY)
                self.assertEqual((409, NOBODY), (refused.status, message(refused)), refused.data)


for _name in dir(held.RealStackTests):                                  # its own tests run in its own module
    if _name.startswith('test_') and _name not in RealStackTests.__dict__:
        setattr(RealStackTests, _name, None)


if __name__ == '__main__':
    unittest.main()
