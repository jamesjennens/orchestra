"""A claim sent again says "yours" only while the caller still holds the task (kittrial-xdik).

A claims a task, the answer is lost, somebody else is given the task, and A sends the same claim
with the same key: the stored answer said 200 with A as the assignee, and two workers worked on
one task. An old answer comes back by more than one way:

* the service's idempotency record of a committed claim (``replay``);
* after an unknown outcome the claim goes to the endpoint again under the same operation identity,
  and the endpoint's journal answers with the envelope it kept;
* the service's own result store answers under that identity, also when the idempotency record is gone.

Each reads the holder at the moment of the repeat, before anything else is asked or written. The
classes run against the strict stub, whose journal is the endpoint's own (``http_authority.run_guarded``);
``RealEndpointTests`` runs the real endpoint over a small fake bd; ``RealStackTests`` needs a real bd.
"""
import copy
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import claiming
import http_authority
import http_service
import test_claim_held as held
import test_http_review_fixes as fixes
from http_auth import HttpError

try:
    import test_merge_gate_750 as gate
except ImportError:  # pragma: no cover - the endpoint needs fcntl (POSIX)
    gate = None

try:
    import fcntl  # noqa: F401 - only whether there is one: the write of a project's claiming setting needs it
except ImportError:  # pragma: no cover - POSIX only
    fcntl = None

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

    def initialize_canonical(self, project_id):
        """The stub keeps a project's journal in ``<root>/<project>`` and the real endpoint in
        ``<root>/projects/<project>``, where the service reads it: one directory here."""
        super().initialize_canonical(project_id)
        (self.canonical_root / project_id).symlink_to(self.canonical_root / 'projects' / project_id, target_is_directory=True)

    def put(self, task=None, **fields):
        """The row as a write on the host route leaves it; a None takes the field off it."""
        path = self.canonical_root / 'canonical.json'
        state = json.loads(path.read_text(encoding='utf-8'))
        row = next(row for row in state['rows'] if row['id'] == (task or self.task))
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
        self.store.records.delete('idempotency', self.digest())

    # -- what a request leaves behind ------------------------------------------------------------
    def digest(self):
        """The id of the claim's idempotency record."""
        target = 'POST %s/%s/claim' % (self.tasks, self.task)
        principal = self.service.authenticate(self.tokens['casey'])
        return self.service._idempotency_key(principal, self.pid, 'tasks.claim %s' % target, KEY)

    def record(self):
        return self.store.records.get('idempotency', self.digest())

    def watch(self):
        """A wake request for this task that waits for its first write."""
        row = dict(id='wake-1', project=self.pid, recipient=self.casey, task=self.task, note=None, state='accepted',
                   created_at=1.0, accepted_at=1.0, attempts=1)
        self.service.state['wake_requests'] = {'wake-1': row}
        self.service.__dict__.pop('_agent_last_write_at', None)

    def traces(self):
        """Everything a claim leaves in the service, and the tracker's rows."""
        return {'audit': [entry for entry in copy.deepcopy(self.service.state['audit']) if entry['action'] == 'tasks.claim'],
                'wakes': copy.deepcopy(self.service.state.get('wake_requests')),
                'last write': dict(self.service.__dict__.get('_agent_last_write_at') or {}),
                'key': self.record(),
                'results': self.results(),
                'rows': (self.canonical_root / 'canonical.json').read_text(encoding='utf-8')}

    def results(self):
        """The rows of the service's result store: key, payload and the end of their time."""
        with sqlite3.connect(str(self.store.records.path)) as connection:
            found = connection.execute("SELECT key, payload, expires_confirmed FROM records WHERE kind = 'result' "
                                       'ORDER BY key').fetchall()
        connection.close()
        return found

    def raw(self, sql, *values):
        """One statement on the service's record store, as nothing in the service would write it."""
        with sqlite3.connect(str(self.store.records.path)) as connection:
            changed = connection.execute(sql, values).rowcount
        connection.close()
        return changed

    def journal(self):
        return http_authority.journal_path(self.canonical_root / 'projects' / self.pid)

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

    def test_a_holder_in_other_capitals_is_another_holder(self):
        self.first()
        self.put(assignee=self.casey.upper())
        self.assertEqual(409, self.claim('casey', self.task, key='claim-key-0000000002').status)
        repeat = self.again()
        self.assertEqual((409, {'held_by': self.casey.upper()}),
                         (repeat.status, repeat.data['error']['detail'] if repeat.status == 409 else None))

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
                with mock.patch.object(self.backend, 'get_task', second):               # and from the first read on
                    repeat = self.again()
                self.assertEqual((503, 'unavailable'), (repeat.status, (repeat.data.get('error') or {}).get('code')
                                                        if isinstance(repeat.data, dict) else None), repeat.data)
        with self.subTest(read='a row that is marked as unreadable'):
            for good in (0, 1):
                reads = []

                def marked(*args):
                    reads.append(args)
                    return get_task(*args) if len(reads) <= good else {'id': self.task, 'malformed': True}
                with mock.patch.object(self.backend, 'get_task', marked):
                    repeat = self.again()
                self.assertEqual((409, 'unreadable_row'), (repeat.status, repeat.data['error']['code'])
                                 if repeat.status != 200 else repeat.status)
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


class AgentCase(Case):
    """The caller is an agent: the service keeps the time of its last write, and it can have a claim limit."""

    LIMIT = 50
    WAYS = UnknownOutcomeTests.WAYS

    def setUp(self):
        super().setUp()
        made = self.request('POST', '/v1/agents', {
            'name': 'worker-bee', 'tool': 'cli', 'model': 'test', 'machine': 'desk', 'working_directory': '/work',
            'projects': [self.pid], 'claim_limit': self.LIMIT}, token=self.tokens['alex'])
        self.assertEqual(201, made.status, made.data)
        self.casey, self.tokens['casey'] = made.data['agent']['id'], made.data['credential']['secret']
        self.claiming = 'open'

    def lose(self, way):
        self.task = self.new(way)
        getattr(self, way)()

    def set_claiming(self, value):
        answer = self.request('PUT', '/v1/projects/%s/claiming' % self.pid, {'claiming': value}, token=self.tokens['alex'])
        self.assertEqual(200, answer.status, answer.data)
        self.claiming = value

    def reopened_dependency(self):
        """An open task that ``self.task`` depends on."""
        blocker = self.new('blocker')
        self.put(dependencies=[{'issue_id': self.task, 'depends_on_id': blocker, 'type': 'blocks'}])
        return blocker


class RefusedRepeatLeavesNothingTests(AgentCase):
    """A refused repeat leaves the same traces as one of a committed key: none, and the key is kept."""

    def shapes(self):
        """What became of the task, and how the repeat is refused."""
        def unread(answer):
            self.assertEqual((503, 'unavailable'), (answer.status, answer.data['error']['code'])
                             if answer.status != 200 else answer.status)
            self.assertIsNone(answer.headers.get('x-server-time'))
        return (('somebody else holds it', dict(assignee=self.drew), lambda answer: self.refused_as_held(answer, self.drew, 'drew')),
                ('nobody holds it', dict(assignee=None, status='open'), self.refused_as_nobodys),
                ('it cannot be read', None, unread))

    def test_after_an_unknown_outcome(self):
        for way in ('first',) + self.WAYS:
            for name, change, refused in self.shapes():
                with self.subTest(way=way, task=name):
                    self.lose(way)
                    self.watch()
                    if change is not None:
                        self.put(**change)
                    before = self.traces()
                    for _ in range(2):
                        if change is None:
                            with mock.patch.object(self.backend, 'get_task', side_effect=http_service.EndpointBackend._unread()):
                                answer = self.again()
                        else:
                            answer = self.again()
                        refused(answer)
                        self.assertEqual(before, self.traces())
                    self.put(assignee=self.casey, status='in_progress')         # the answer is still there for the holder
                    after = self.again()
                    self.assertEqual((200, self.casey), (after.status, after.data[0]['assignee'] if after.status == 200 else None))

    def in_between(self, change, late=False):
        """The repeat, while the first try ends and the task changes. That is between the first question and the
        reservation, so the question is asked again; or, ``late``, after that one too, so the backend finds the answer."""
        owner, name = (self.service, 'claim_gate') if late else (self.service, 'idempotency_reserve')
        original, seen = getattr(owner, name), []

        def then(*args, **options):
            if not seen:
                seen.append(None)
                self.lose_the_answer()
                self.watch()
                if change is not None:
                    self.put(**change)
                seen[0] = self.traces()
            return original(*args, **options)
        invoke, get_task = self.backend.invoke, self.backend.get_task
        sent = []

        def invoked(*args, **options):
            answer = invoke(*args, **options)
            if seen[0] is not None:
                sent.append(True)
            return answer

        def read(*args):
            if change is None and seen and seen[0] is not None and (sent or not late):
                raise http_service.EndpointBackend._unread()
            return get_task(*args)
        with mock.patch.object(owner, name, then), \
                mock.patch.object(self.backend, 'invoke', invoked), mock.patch.object(self.backend, 'get_task', read):
            answer = self.again()
        self.assertEqual([True] if late else [], sent)
        return seen[0], answer

    def test_an_answer_that_was_kept_only_after_the_question(self):
        for late in (False, True):
            for name, change, refused in self.shapes():
                with self.subTest(task=name, late=late):
                    self.task = self.new('one')
                    before, answer = self.in_between(change, late)
                    refused(answer)
                    self.assertEqual('unknown', before['key']['state'])
                    self.assertEqual(before, self.traces())
                    self.put(assignee=self.casey, status='in_progress')
                    after = self.again()
                    self.assertEqual((200, self.casey), (after.status, after.data[0]['assignee'] if after.status == 200 else None))

    def test_a_key_that_had_no_record(self):
        """The repeat reserves the key anew, and the task changes after the holder was judged the first time."""
        for name, change, refused in self.shapes():
            with self.subTest(task=name):
                self.lose('lose_the_record')
                self.assertIsNone(self.record())
                reserve, get_task, reserved = self.service.idempotency_reserve, self.backend.get_task, []

                def then(*args, **options):
                    found = reserve(*args, **options)
                    reserved.append(found[0])
                    if change is not None:
                        self.put(**change)
                    return found

                def read(*args):
                    if change is None and reserved:
                        raise http_service.EndpointBackend._unread()
                    return get_task(*args)
                with mock.patch.object(self.service, 'idempotency_reserve', then), mock.patch.object(self.backend, 'get_task', read):
                    refused(self.again())
                self.assertEqual((['new'], 'unknown'), (reserved, (self.record() or {}).get('state')))

    def test_an_answer_given_to_the_holder_does_leave_them(self):
        """The other side: what the refusals above must not leave is left by an answer that goes out."""
        self.lose_the_answer()
        self.watch()
        before = len(self.traces()['audit'])
        self.assertEqual(200, self.again().status)
        after = self.traces()
        self.assertEqual(['committed'], [entry['outcome'] for entry in after['audit'][before:]])
        self.assertIn('first_write_at', after['wakes']['wake-1'])
        self.assertEqual([self.casey], list(after['last write']))
        self.assertEqual('committed', after['key']['state'])


class NoGuardForAKeptAnswerTests(AgentCase):
    """With a kept answer the holder alone decides; what a new claim is asked is not asked."""

    LIMIT = 1
    GUARDS = ('_refuse_record_anchor', '_refuse_requirement_record', '_refuse_open_dependency_closed',
              '_refuse_claim_over_limit', '_claiming_mode')

    def each_way(self, body):
        for way in ('first',) + self.WAYS:
            with self.subTest(way=way):
                self.lose(way)
                try:
                    body()
                finally:
                    if self.claiming != 'open':
                        self.set_claiming('open')
                    for row in self.canonical_rows():
                        self.put(row['id'], assignee=None, status='open')       # the agent holds nothing again

    def is_kept(self):
        answer = self.again()
        self.assertEqual((200, self.casey), (answer.status, answer.data[0]['assignee'] if answer.status == 200 else message(answer)))

    def test_no_guard_is_asked(self):
        def body():
            asked = []

            def spy(name):
                original = getattr(http_service.ApiHandler, name)

                def called(handler, *args, **options):
                    asked.append(name)
                    return original(handler, *args, **options) if not isinstance(
                        vars(http_service.ApiHandler)[name], staticmethod) else original(*args, **options)
                return mock.patch.object(http_service.ApiHandler, name, called)
            patches = [spy(name) for name in self.GUARDS]
            for patch in patches:
                patch.start()
            try:
                self.is_kept()
                self.put(assignee=self.drew)
                self.refused_as_held(self.again(), self.drew, 'drew')
            finally:
                for patch in patches:
                    patch.stop()
            self.assertEqual([], asked)
        self.each_way(body)

    def test_a_dependency_that_was_opened_again(self):
        def body():
            blocker = self.reopened_dependency()
            self.is_kept()
            self.put(status='closed')
            self.is_kept()
            with mock.patch.object(self.backend, 'read_tasks', side_effect=http_service.EndpointBackend._unread()):
                self.is_kept()
            self.put(assignee=self.drew)
            self.refused_as_held(self.again(), self.drew, 'drew')
            self.assertIn(blocker, message(self.claim('alex', self.task)))      # a new claim is refused by it
        self.each_way(body)

    def test_a_task_that_became_a_requirement_record(self):
        def body():
            self.put(labels=['requirement'])
            self.assertIn('not a unit of work', message(self.claim('alex', self.task)))
            self.is_kept()
        self.each_way(body)

    @unittest.skipIf(fcntl is None, 'endpoint imports fcntl (POSIX-only)')
    def test_the_setting_assigned(self):
        def body():
            self.set_claiming('assigned')
            self.put(assignee=None, status='open')
            before = self.traces()
            self.refused_as_nobodys(self.again())                       # no repeat was answered before this one
            self.refused_as_nobodys(self.again())
            self.assertEqual(before, self.traces())
            self.assertEqual(claiming.CLAIM_REFUSAL, message(self.claim('alex', self.task)))
            self.put(assignee=self.casey, status='in_progress')
            self.is_kept()
        self.each_way(body)

    def test_an_agent_at_its_limit(self):
        def body():
            one = self.task
            for change in (dict(assignee=self.drew), dict(assignee=None, status='open')):
                self.put(one, **change)
                two = self.new('two')
                taken = self.claim('casey', two)
                self.assertEqual(200, taken.status, taken.data)
                self.assertTrue(self.claim('casey', self.new('three')).data['error']['detail'].get('claim_limit_refusal'))
                before = self.traces()
                if change['assignee']:
                    self.refused_as_held(self.again(), self.drew, 'drew')
                else:
                    self.refused_as_nobodys(self.again())
                self.assertEqual(before, self.traces())
                self.put(two, assignee=None, status='open')
        self.each_way(body)


class EndedAfterTheQuestionTests(AgentCase):
    """The first try is still on its way when the repeat asks for a kept answer, and ends before the key is reserved."""

    LIMIT = 1

    def repeat(self, *then):
        reserve, seen = self.service.idempotency_reserve, []

        def in_between(*args, **options):
            if not seen:
                seen.append(None)
                self.lose_the_answer()
                for step in then:
                    step()
                seen[0] = self.traces()
            return reserve(*args, **options)
        with mock.patch.object(self.service, 'idempotency_reserve', in_between):
            return seen, self.again()

    def nobody(self):
        self.put(assignee=None, status='open')

    @unittest.skipIf(fcntl is None, 'endpoint imports fcntl (POSIX-only)')
    def test_the_setting_assigned(self):
        seen, answer = self.repeat(self.nobody, lambda: self.set_claiming('assigned'))
        self.refused_as_nobodys(answer)
        self.assertEqual(seen, [self.traces()])

    def test_an_agent_at_its_limit(self):
        for shape, change, refused in (
                ('nobody holds it', self.nobody, self.refused_as_nobodys),
                ('somebody else holds it', lambda: self.put(assignee=self.drew),
                 lambda answer: self.refused_as_held(answer, self.drew, 'drew'))):
            with self.subTest(task=shape):
                self.task, two = self.new('one'), self.new('two')
                seen, answer = self.repeat(change, lambda: self.put(two, assignee=self.casey, status='in_progress'))
                refused(answer)
                self.assertEqual(seen, [self.traces()])
                self.put(two, assignee=None, status='open')

    def test_the_holder_gets_the_answer(self):
        _seen, answer = self.repeat()
        self.assertEqual((200, self.casey), (answer.status, answer.data[0]['assignee'] if answer.status == 200 else None))
        self.assertEqual('committed', self.record()['state'])

    def test_a_store_that_cannot_be_read_at_the_second_question(self):
        kept, asked = self.backend.answer_kept, []

        def failing(*args, **options):
            asked.append(True)
            if len(asked) > 2:                                          # the first is the repeat's, the second the first try's
                raise sqlite3.OperationalError('disk I/O error')
            return kept(*args, **options)
        with mock.patch.object(self.backend, 'answer_kept', failing):
            seen, answer = self.repeat()
        self.assertEqual((3, 503, 'unavailable'), (len(asked), answer.status, answer.data['error']['code']
                                                   if answer.status != 200 else None))
        self.assertEqual(seen, [self.traces()])

    def test_only_a_key_that_is_there_already_is_asked_for_twice(self):
        with mock.patch.object(self.backend, 'answer_kept', wraps=self.backend.answer_kept) as asked:
            self.first()
        self.assertEqual(1, asked.call_count)
        self.nobody()
        self.task = self.new('never arrived')
        with mock.patch.object(self.backend, '_run', side_effect=HttpError(503, 'uncertain', 'timed out')):
            with mock.patch.object(self.backend, 'get_task', return_value={'id': self.task, 'status': 'open'}), \
                    mock.patch.object(http_service.ApiHandler, '_refuse_claim_over_limit'), \
                    mock.patch.object(http_service.ApiHandler, '_claiming_mode', return_value='open'):
                self.assertEqual(503, self.again().status)
        self.assertEqual('unknown', self.record()['state'])
        with mock.patch.object(self.backend, 'answer_kept', wraps=self.backend.answer_kept) as asked:
            self.assertEqual(200, self.again().status)
        self.assertEqual(2, asked.call_count)


class NewClaimTests(AgentCase):
    """Without a kept answer every guard is asked as before, with its sentence and its audit entry."""

    LIMIT = 1

    def refused_by(self, sentence, status=409, audit=()):
        """The same for a key that was never sent, for none, and for one whose claim never arrived."""
        for name, key in (('no key', None), ('a new key', 'claim-key-0000000009'), ('a claim that never arrived', KEY)):
            with self.subTest(key=name):
                before = self.traces()
                answer = self.claim('casey', self.task, key=key)
                self.assertEqual((status, True), (answer.status, sentence in message(answer)), answer.data)
                after = self.traces()
                self.assertEqual(list(audit), [(entry['outcome'], entry['reason']) for entry in after['audit'][len(before['audit']):]])
                self.assertEqual((before['rows'], before['wakes'], before['last write']),
                                 (after['rows'], after['wakes'], after['last write']))
                if key == KEY and audit:
                    self.assertIsNone(after['key'])                             # a refusal of a new claim frees the key

    def never_arrived(self):
        """The first claim was sent and its outcome is unknown; it never reached the tracker."""
        run = self.backend._run

        def never(action, project, actor, args, *rest, **options):
            if '--claim' in args:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return run(action, project, actor, args, *rest, **options)
        with mock.patch.object(self.backend, '_run', never):
            self.assertEqual(503, self.claim('casey', self.task, key=KEY).status)
        self.assertEqual('unknown', self.record()['state'])
        self.watch()

    def test_an_open_dependency(self):
        self.never_arrived()
        blocker = self.reopened_dependency()
        if fcntl is not None:
            self.set_claiming('assigned')                               # the dependency is asked first, as before
        self.refused_by('Task is blocked by an open dependency: `%s`' % blocker)

    def test_a_requirement_record(self):
        self.never_arrived()
        self.put(labels=['requirement'])
        self.refused_by('This is a requirement record, not a unit of work, so it cannot be claimed.')

    def test_a_record_anchor(self):
        self.never_arrived()
        with mock.patch.object(http_service, 'is_record_anchor', lambda row: True):
            self.refused_by('Task not found', status=404)

    @unittest.skipIf(fcntl is None, 'endpoint imports fcntl (POSIX-only)')
    def test_the_setting_assigned(self):
        self.never_arrived()
        self.set_claiming('assigned')
        self.refused_by(claiming.CLAIM_REFUSAL, audit=[('rejected', 'conflict')])

    def test_an_agent_at_its_limit(self):
        self.never_arrived()
        self.assertEqual(200, self.claim('casey', self.new('two')).status)
        self.service.__dict__.pop('_agent_last_write_at', None)
        self.refused_by('claim', audit=[('rejected', 'conflict')])
        answer = self.claim('casey', self.task)
        self.assertEqual((409, True), (answer.status, answer.status == 409
                                       and answer.data['error']['detail'].get('claim_limit_refusal')), answer.data)

    def test_a_task_of_somebody_else(self):
        self.never_arrived()
        self.put(assignee=self.drew, status='in_progress')
        for key in (None, 'claim-key-0000000009'):
            before = self.traces()
            answer = self.claim('casey', self.task, key=key)
            self.refused_as_held(answer, self.drew, 'drew')
            self.assertEqual([('rejected', 'conflict')],
                             [(entry['outcome'], entry['reason']) for entry in self.traces()['audit'][len(before['audit']):]])

    def test_a_name_that_is_not_the_callers_is_refused_after_them(self):
        blocker = self.reopened_dependency()
        for key in (None, KEY):
            answer = self.request('POST', '%s/%s/claim' % (self.tasks, self.task), {'actor': 'somebody-else'},
                                  token=self.tokens['casey'], key=key)
            self.assertEqual((409, True), (answer.status, blocker in message(answer)), answer.data)
        self.put(dependencies=None)
        answer = self.request('POST', '%s/%s/claim' % (self.tasks, self.task), {'actor': 'somebody-else'},
                              token=self.tokens['casey'], key=KEY)
        self.assertEqual(403, answer.status, answer.data)

    def test_a_first_read_without_a_row_is_an_error(self):
        for row in (None, [], 'text'):
            for key in (None, KEY):
                with self.subTest(row=row, key=key):
                    before = self.traces()
                    with mock.patch.object(self.backend, 'get_task', lambda *_: row):
                        answer = self.claim('casey', self.task, key=key)
                    self.assertEqual((503, 'unavailable'), (answer.status, answer.data['error']['code']), answer.data)
                    self.assertEqual(before, self.traces())

    def test_the_key_of_another_request_is_refused_as_before(self):
        """Another body under the same key is another request: no answer is kept to it, whoever holds the task."""
        self.first()
        self.put(assignee=self.drew)
        answer = self.request('POST', '%s/%s/claim' % (self.tasks, self.task), {'actor': self.casey},
                              token=self.tokens['casey'], key=KEY)
        self.assertEqual((409, 'Idempotency key reused with a different request payload'), (answer.status, message(answer)))


class EndOfItsTimeTests(AgentCase):
    """An answer that is close to the end of its time counts as none, in each of the three stores."""

    def ends_in(self, seconds, kinds, later=0):
        """The answers of ``kinds`` end in ``seconds``; those of the other stores are gone. The journal's last
        write was ``later`` seconds after the claim: with 0, nothing else was written in the project since."""
        now, day = time.time(), http_authority.JOURNAL_COMMITTED_RETENTION_SECONDS
        for kind in ('idempotency', 'result'):
            if kind in kinds:
                self.assertLess(0, self.raw('UPDATE records SET expires_confirmed = ? WHERE kind = ?', now + seconds, kind))
            else:
                self.raw('DELETE FROM records WHERE kind = ?', kind)
        with sqlite3.connect(str(self.journal())) as connection:
            if 'journal' in kinds:
                changed = connection.execute("UPDATE operations SET at = ? WHERE route = 'tasks.claim'", (now + seconds - day,))
                self.assertLess(0, changed.rowcount)
                changed = connection.execute("UPDATE meta SET value = ? WHERE key = 'high_water'", (now + seconds - day + later,))
                self.assertEqual(1, changed.rowcount)
            else:
                connection.execute('DELETE FROM operations')
        connection.close()

    def test_close_to_the_end_it_is_a_new_claim(self):
        for kinds in (('idempotency',), ('result',), ('journal',), ('idempotency', 'result', 'journal')):
            for seconds, later, kept in ((40, 0, False), (600, 0, True), (-10, 30, False), (40, 80000, False), (600, 80000, True)):
                if later == 80000 and kinds != ('journal',):
                    continue                                            # the journal's clock only
                with self.subTest(stores=kinds, seconds=seconds, later=later):
                    self.task = self.new('one')
                    self.first()
                    blocker = self.reopened_dependency()
                    self.put(assignee=None, status='open')
                    self.ends_in(seconds, kinds, later)
                    answer = self.again()
                    self.assertEqual((409, True), (answer.status, (NOBODY if kept else blocker) in message(answer)), answer.data)
                    self.assertEqual(('open', None), self.held(self.task))

    def test_a_clock_in_doubt_that_is_trusted_again_within_the_margin(self):
        """After a jump the journal's clock goes on from before it, for an hour. The answer ran out an hour ago by
        the clock of the system: while the doubt lasts it is kept, and not when the doubt ends within the margin."""
        day, hour = http_authority.JOURNAL_COMMITTED_RETENTION_SECONDS, http_authority.JOURNAL_SUSPECT_SETTLE_SECONDS
        for since, kept in ((hour - 600, True), (hour - 30, False)):
            with self.subTest(in_doubt_for=since):
                self.task = self.new('one')
                self.lose_the_answer()
                blocker = self.reopened_dependency()
                self.put(assignee=None, status='open')
                now = time.time()
                with sqlite3.connect(str(self.journal())) as connection:
                    connection.execute("UPDATE operations SET at = ? WHERE route = 'tasks.claim'", (now - day - hour,))
                    connection.executemany('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', (
                        ('high_water', now), ('suspect', 1), ('anchor', now - day - hour), ('suspect_since', now - since)))
                connection.close()
                answer = self.again()
                self.assertEqual((409, True), (answer.status, (NOBODY if kept else blocker) in message(answer)), answer.data)
                with sqlite3.connect(str(self.journal())) as connection:
                    connection.execute("UPDATE meta SET value = 0 WHERE key = 'suspect'")
                connection.close()

    def test_a_refused_repeat_makes_no_answer_last_longer(self):
        """An answer that counts as none can still come out of the journal. It goes into the result store, with
        a new time of its own, only when the holder gets it."""
        self.lose_the_answer()
        self.put(assignee=None, status='open')
        self.ends_in(40, ('idempotency', 'journal'))
        for _ in range(2):
            self.refused_as_nobodys(self.again())
            self.assertEqual(([], 'unknown'), (self.results(), self.record()['state']))
        self.put(assignee=self.casey, status='in_progress')
        answer = self.again()
        self.assertEqual((200, self.casey), (answer.status, answer.data[0]['assignee'] if answer.status == 200 else None))
        self.assertEqual([({'actor': self.casey}, answer.data)],
                         [(json.loads(payload).get('binding'), json.loads(payload)['result']) for _, payload, _ in self.results()])

    def test_one_that_lasts_is_enough(self):
        self.first()
        self.put(assignee=None, status='open')
        self.raw("UPDATE records SET expires_confirmed = ? WHERE kind = 'idempotency'", time.time() + 40)
        if fcntl is not None:
            self.set_claiming('assigned')
        self.reopened_dependency()
        self.refused_as_nobodys(self.again())


class OnlyItsOwnRowTests(AgentCase):
    """A journal row counts for this caller, this route and this operation only."""

    def test_a_row_of_somebody_else_does_not_count(self):
        agent = self.service.authenticate(self.tokens['casey'])
        another = 'user:%s|cred:%s|session:another' % (agent.user_id, agent.credential_id)
        for column, value in (('principal', 'user:usr_other|cred:-|session:-'), ('principal', another), ('principal', None), ('route', 'tasks.update'),
                              ('actor', 'somebody-else'), ('state', 'unknown'), ('envelope_omitted', 1),
                              ('envelope', json.dumps({'returncode': 2, 'stdout': '', 'stderr': 'no'}))):
            with self.subTest(column=column, value=value):
                self.task = self.new('one')
                self.lose_the_answer()
                blocker = self.reopened_dependency()
                self.put(assignee=None, status='open')
                self.refused_as_nobodys(self.again())
                with sqlite3.connect(str(self.journal())) as connection:
                    connection.execute("UPDATE operations SET %s = ? WHERE route = 'tasks.claim'" % column, (value,))
                connection.close()
                answer = self.again()
                self.assertEqual((409, True), (answer.status, blocker in message(answer)), answer.data)


class AnotherSessionTests(Case):
    """The endpoint gives a journaled answer to the session that asked for it. For another one there is none."""

    def test_a_second_session_gets_the_checks_of_a_new_claim(self):
        self.lose_the_answer()
        first = self.tokens['casey']
        blocker = self.new('blocker')
        self.put(dependencies=[{'issue_id': self.task, 'depends_on_id': blocker, 'type': 'blocks'}])
        for change in ({}, dict(assignee=None, status='open')):
            with self.subTest(change=change):
                self.put(**change)
                self.tokens['casey'] = self.login('casey', 'casey-password-1')[0]
                answer = self.again()
                self.assertEqual((409, True), (answer.status, blocker in message(answer)), answer.data)
        self.tokens['casey'] = first
        self.refused_as_nobodys(self.again())


class AnotherNameTests(Case):
    """A stored claim result belongs to the name it was given to, also when the key's record is gone."""

    def send(self, name):
        return self.request('POST', '%s/%s/claim' % (self.tasks, self.task), {'actor': name}, token=self.secret, key=KEY)

    def test_the_result_of_one_name_is_not_given_to_another(self):
        self.secret = self.issue_credential(self.tokens['alex'], self.pid, label='w', actor='worker-a')['secret']
        first = self.send('worker-a/one')
        self.assertEqual(200, first.status, first.data)
        self.new('a task to offer')
        kept = self.results()
        for holder in ('worker-a/two', 'worker-a/one', None):
            with self.subTest(holder=holder):
                self.put(assignee=holder, status='in_progress' if holder else 'open')
                self.raw("DELETE FROM records WHERE kind = 'idempotency'")
                before = self.traces()
                answer = self.send('worker-a/two')
                self.assertEqual((409, 'Idempotency key reused with a different request payload'),
                                 (answer.status, message(answer) if answer.status != 200 else answer.data))
                self.assertIsNone(answer.data['error'].get('detail'))   # it is about the key: no other tasks are offered
                self.assertEqual((before['rows'], kept), (self.traces()['rows'], self.results()))
        self.put(assignee='worker-a/one', status='in_progress')
        self.raw("DELETE FROM records WHERE kind = 'idempotency'")
        self.assertEqual((200, first.data), (self.send('worker-a/one').status, self.send('worker-a/one').data))

    def test_another_name_gets_the_checks_of_a_new_claim(self):
        self.secret = self.issue_credential(self.tokens['alex'], self.pid, label='w', actor='worker-a')['secret']
        self.assertEqual(200, self.send('worker-a/one').status)
        self.raw("DELETE FROM records WHERE kind = 'idempotency'")
        blocker = self.new('blocker')
        self.put(assignee=None, status='open', dependencies=[{'issue_id': self.task, 'depends_on_id': blocker, 'type': 'blocks'}])
        self.refused_as_nobodys(self.send('worker-a/one'))
        answer = self.send('worker-a/two')
        self.assertEqual((409, True), (answer.status, blocker in message(answer)), answer.data)

    def test_a_row_without_a_name_counts_as_before(self):
        """As a kit from before the name was kept wrote it."""
        self.first()
        payload = json.loads(self.results()[0][1])
        payload.pop('binding', None)
        self.raw("UPDATE records SET payload = ? WHERE kind = 'result'", json.dumps(payload))
        self.raw("DELETE FROM records WHERE kind = 'idempotency'")
        with sqlite3.connect(str(self.journal())) as connection:
            connection.execute('DELETE FROM operations')
        connection.close()
        with mock.patch.object(self.backend, '_run', wraps=self.backend._run) as asked:
            answer = self.again()
        self.assertEqual((200, payload['result']), (answer.status, answer.data))
        self.assertEqual({'show'}, {call.args[3][0] for call in asked.call_args_list})
        self.put(assignee=self.drew)
        self.raw("DELETE FROM records WHERE kind = 'idempotency'")
        self.refused_as_held(self.again(), self.drew, 'drew')


class QuestionWritesNothingTests(AgentCase):
    """Whether an answer is kept is asked without a write: the journal and its folder stay as they are."""

    def folder(self):
        """The journal's files with their bytes; of the ``-shm``, an index in memory that readers use too, the name."""
        path = self.journal()
        return {name.name: None if name.name.endswith('-shm') else name.read_bytes()
                for name in path.parent.iterdir() if name.name.startswith('.http-operations')}

    def edit(self, *statements):
        with sqlite3.connect(str(self.journal())) as connection:
            for statement in statements:
                connection.execute(statement)
        connection.close()

    def gone(self):
        for name in list(self.journal().parent.glob(self.journal().name + '*')):
            name.unlink()

    def older(self):
        """The journal as the kit before the last change of its schema left it."""
        columns = ', '.join(name for name, _ in http_authority.OperationJournal._COLUMNS if name != 'aged_from')
        self.edit('CREATE TABLE before AS SELECT %s FROM operations' % columns, 'DROP TABLE operations',
                  'ALTER TABLE before RENAME TO operations', "UPDATE meta SET value = 5 WHERE key = 'schema'",
                  "DELETE FROM meta WHERE key = 'jump_credit'")

    def document(self):
        """The journal as the JSON file that a much older kit wrote."""
        document = http_authority.OperationJournal(self.journal()).export_document()
        self.gone()
        self.journal().with_name(http_authority.LEGACY_JOURNAL_FILENAME).write_text(json.dumps(document), encoding='utf-8')

    def test_the_folder_is_the_same_after_it(self):
        def as_it_is():
            pass

        def rollback_mode():
            connection = sqlite3.connect(str(self.journal()))
            self.assertEqual('delete', connection.execute('PRAGMA journal_mode = DELETE').fetchone()[0])
            connection.close()

        def in_use():
            self.user = sqlite3.connect(str(self.journal()), isolation_level=None)
            self.addCleanup(self.user.close)
            self.user.execute("INSERT INTO meta VALUES ('a write that is only in the log', 1)")
            self.assertIn(self.journal().name + '-wal', self.folder())

        def empty():
            self.gone()
            self.journal().write_bytes(b'')
        for shape, kept in ((as_it_is, True), (rollback_mode, True), (in_use, True), (self.older, False), (self.document, False),
                            (empty, False), (self.gone, False)):
            with self.subTest(journal=shape.__name__):
                self.user = None
                self.gone()
                self.task = self.new('one')
                self.lose_the_answer()
                blocker = self.reopened_dependency()
                self.put(assignee=None, status='open')
                shape()
                before = self.folder()
                answer = self.again()
                self.assertEqual((409, True), (answer.status, (NOBODY if kept else blocker) in message(answer)), answer.data)
                self.assertEqual(before, self.folder())
                if self.user is not None:
                    self.user.close()
                legacy = self.journal().with_name(http_authority.LEGACY_JOURNAL_FILENAME)
                if legacy.exists():
                    legacy.unlink()

    def test_an_answer_of_a_store_from_before_is_judged_when_the_endpoint_has_migrated_it(self):
        for shape in (self.older, self.document):
            with self.subTest(journal=shape.__name__):
                self.gone()
                self.task = self.new('one')
                self.lose_the_answer()
                shape()
                self.put(assignee=None, status='open')
                self.refused_as_nobodys(self.again())
                self.assertEqual(('open', None), self.held(self.task))
                self.assertEqual(([], 'unknown'), (self.results(), self.record()['state']))
                self.put(assignee=self.casey, status='in_progress')
                answer = self.again()
                self.assertEqual((200, self.casey), (answer.status, answer.data[0]['assignee'] if answer.status == 200 else None))
                self.raw("DELETE FROM records WHERE kind = 'result'")

    @unittest.skipIf(os.name != 'posix' or not hasattr(os, 'geteuid') or os.geteuid() == 0,
                     'file modes that keep the owner from writing are POSIX, and do not hold for root')
    def test_a_journal_that_may_only_be_read(self):
        self.first()
        self.put(assignee=None, status='open')
        self.task = self.new('two')
        blocker = self.reopened_dependency()
        path = self.journal()
        os.chmod(path, 0o444)
        self.addCleanup(os.chmod, path, 0o644)
        before = self.folder()
        answer = self.claim('casey', self.task, key='claim-key-0000000009')
        self.assertEqual((409, True), (answer.status, blocker in message(answer)), answer.data)
        self.assertEqual(before, self.folder())

    @unittest.skipIf(os.name != 'posix', 'links need a right of their own on Windows')
    def test_a_link_is_an_error_and_its_target_is_not_touched(self):
        path, target = self.journal(), self.tmp / 'somewhere else'
        self.first()
        for content in (b'', b'some text', path.read_bytes(), None):
            with self.subTest(target=content and content[:9]):
                self.gone()
                if target.exists():
                    target.unlink()
                if content is not None:
                    target.write_bytes(content)
                path.symlink_to(target)
                before = self.traces()
                answer = self.claim('casey', self.task, key='claim-key-0000000009')
                self.assertEqual((503, 'unavailable'), (answer.status, answer.data['error']['code']
                                                        if answer.status != 200 else None))
                self.assertEqual(content, target.read_bytes() if target.exists() else None)
                self.assertEqual([path.name], sorted(self.folder() if content is not None else [path.name]))
                self.assertEqual(before, self.traces())

    def test_a_store_that_stays_busy_is_an_error_after_a_short_wait(self):
        self.lose_the_answer()
        user = sqlite3.connect(str(self.journal()), isolation_level=None)
        self.addCleanup(user.close)
        user.execute('PRAGMA journal_mode = PERSIST')
        for begin in ('BEGIN', 'BEGIN EXCLUSIVE'):
            user.execute(begin)
            user.execute("UPDATE meta SET value = value WHERE key = 'schema'")
            if begin == 'BEGIN':
                user.execute('COMMIT')
        self.assertTrue(os.path.exists(str(self.journal()) + '-journal'))
        started = time.monotonic()
        answer = self.again()
        self.assertEqual((503, 'unavailable'), (answer.status, answer.data['error']['code'] if answer.status != 200 else None))
        self.assertLess(time.monotonic() - started, 20)                 # an ordinary use of the journal waits 30 s
        user.execute('ROLLBACK')
        self.assertEqual(200, self.again().status)


class UnreadableStoreTests(AgentCase):
    """A store that cannot be read is an error; nothing is written and the key stays as it was."""

    def raw_key(self):
        with sqlite3.connect(str(self.store.records.path)) as connection:
            found = connection.execute("SELECT * FROM records WHERE kind = 'idempotency' AND key = ?", (self.digest(),)).fetchall()
        connection.close()
        return found

    def unread(self):
        before, key = self.traces(), self.raw_key()
        for _ in range(2):
            answer = self.again()
            self.assertEqual((503, 'unavailable'), (answer.status, answer.data['error']['code'])
                             if answer.status != 200 else answer.status)
            self.assertIn('could not be read just now', message(answer))
            self.assertIsNone(answer.headers.get('x-server-time'))
            self.assertEqual((before, key), (self.traces(), self.raw_key()))

    def damaged_journal(self):
        """The journal as a file that is none, and how to put it back."""
        path = self.journal()
        kept = {name: name.read_bytes() for name in path.parent.glob(path.name + '*')}
        for name in kept:
            name.unlink()
        path.write_bytes(b'this is no database, whatever its name says' * 200)

        def back():
            path.unlink()
            for name, content in kept.items():
                name.write_bytes(content)
        return back

    def test_the_record_of_the_key(self):
        for damaged in ('{"state": "comm', '[]', None):
            with self.subTest(payload=damaged):
                self.task = self.new('one')
                self.first()
                kept = self.raw_key()[0]
                self.raw("UPDATE records SET payload = ? WHERE kind = 'idempotency' AND key = ?", damaged, self.digest())
                self.unread()
                self.raw("UPDATE records SET payload = ? WHERE kind = 'idempotency' AND key = ?", kept[2], self.digest())
                self.assertEqual(200, self.again().status)

    def test_the_result_store(self):
        self.lose_it_in_the_service()
        self.raw("UPDATE records SET payload = 'x' WHERE kind = 'result'")
        self.unread()

    def test_the_journal(self):
        self.lose_the_answer()
        back = self.damaged_journal()
        self.unread()
        back()
        after = self.again()
        self.assertEqual((200, self.casey), (after.status, after.data[0]['assignee'] if after.status == 200 else None))

    def test_a_journal_that_is_no_file(self):
        self.lose_the_answer()
        path = self.journal()
        for name in list(path.parent.glob(path.name + '*')):
            name.unlink()
        path.mkdir()
        self.unread()

    def test_a_new_claim(self):
        self.new('the project has a journal')
        self.assertEqual(200, self.claim('casey', self.new('two'), key='claim-key-0000000002').status)
        self.damaged_journal()
        self.unread()
        self.assertEqual([], self.raw_key())
        self.assertIsNone(next(row for row in self.canonical_rows() if row['id'] == self.task).get('assignee'))


@unittest.skipIf(gate is None or gate.k.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class AnotherRouteTests(gate.WebCase if gate is not None else unittest.TestCase):
    """A route with a ``replay_check`` that does not ask for more is as before: the merge slot's acquire."""

    def test_its_kept_answer_after_an_unknown_outcome_is_not_judged_again(self):
        backend = self.harness.backend
        backend.faults['merge-slot.acquire'] = 1
        self.assertEqual(503, self.acquire('other-route').status)
        self.assertEqual([], self.events())
        with mock.patch.object(backend, 'merge_acquire_replay_guard', wraps=backend.merge_acquire_replay_guard) as judged:
            repeat = self.acquire('other-route')
        self.assertEqual(200, repeat.status, repeat.data)
        self.assertEqual(1, judged.call_count)                          # by the result store's own rule, and no second time
        self.assertEqual(1, len(self.events()))
        self.assertIsNotNone(repeat.headers.get('x-server-time'))
        with mock.patch.object(backend, 'merge_acquire_replay_guard', wraps=backend.merge_acquire_replay_guard) as judged:
            self.assertEqual(200, self.acquire('other-route').status)
        self.assertEqual(1, judged.call_count)                          # the committed answer: its replay_check

    def test_its_answer_out_of_the_journal_is_stored_as_before(self):
        records = self.harness.service.store.records
        self.assertEqual(200, self.acquire('other-route').status)

        def rows(kind):
            with sqlite3.connect(str(records.path)) as connection:
                found = connection.execute('SELECT key FROM records WHERE kind = ?', (kind,)).fetchall()
            connection.close()
            return [row[0] for row in found]
        result, = rows('result')
        records.delete('result', result)
        for key in rows('idempotency'):
            records.delete('idempotency', key)
        repeat = self.acquire('other-route')
        self.assertEqual(200, repeat.status, repeat.data)
        self.assertEqual([result], rows('result'))


#: A bd for the real endpoint: the reads and the claim that the claim route needs, over one JSON file.
FAKE_BD = '''#!%s
import json, sys
argv = sys.argv[1:]
project = argv[argv.index('--directory') + 1]
actor = argv[argv.index('--actor') + 1] if '--actor' in argv else ''
rest = argv[argv.index('--sandbox') + 1:]
if rest[:1] == ['--actor']:
    rest = rest[2:]
path = project + '/rows.json'
rows = json.load(open(path))
if rest[0] == 'export':
    print('\\n'.join(json.dumps(row) for row in rows))
elif rest[0] == 'show':
    ids = [word for word in rest[1:] if not word.startswith('-')]
    found = [row for row in rows if row['id'] in ids]
    if not found:
        sys.exit('Error fetching %%s: no issue found matching "%%s"' %% (ids[0], ids[0]))
    print(json.dumps(found))
elif rest[0] == 'update' and '--claim' in rest:
    row = next(row for row in rows if row['id'] == rest[1])
    if row.get('assignee') and row['assignee'] != actor:
        sys.exit('Error claiming %%s: issue already claimed by %%s' %% (row['id'], row['assignee']))
    if row['status'] not in ('open', 'in_progress'):
        sys.exit('Error claiming %%s: issue not claimable: status %%s' %% (row['id'], row['status']))
    row.update(assignee=actor, status='in_progress', claims=row.get('claims', 0) + 1)
    json.dump(rows, open(path, 'w'))
    print(json.dumps([row]))
else:
    print('[]')
'''


@unittest.skipIf(gate is None or gate.k.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class RealEndpointTests(held.Members, fixes.Harness):
    """The real web service and the real ``endpoint.py`` as its own process, over a fake bd.

    The endpoint asks guards of its own before it looks for a repeat. The service judges the holder first; what
    is left for them to answer is what a holder gets, and that is written down here."""

    TASK = 'pp-one'

    def make_backend(self):
        self.root = self.tmp / 'root'
        _root, self.project = gate.k.make_root(self.root)
        bd = self.root / 'bin' / 'bd'
        bd.parent.mkdir()
        bd.write_text(FAKE_BD % sys.executable, encoding='utf-8')
        os.chmod(bd, 0o755)
        self.rows([self.row(self.TASK), self.row('pp-blocker'),
                   dict(self.row('pp-merge-slot'), labels=['gt:slot'])])
        return http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(self.root), service=self.service)

    @staticmethod
    def row(name):
        return {'id': name, 'title': name, 'status': 'open', 'issue_type': 'task', 'priority': 2, 'labels': [],
                'comments': [], 'dependencies': [], 'created_at': '2026-01-01T00:00:00Z'}

    def rows(self, rows=None):
        path = self.project / 'rows.json'
        if rows is not None:
            path.write_text(json.dumps(rows), encoding='utf-8')
        return json.loads(path.read_text(encoding='utf-8'))

    def put(self, **fields):
        rows = self.rows()
        rows[0].update(fields)
        self.rows(rows)

    def setUp(self):
        super().setUp()
        made = self.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'PP'}, token=self.admin_token())
        self.assertEqual(201, made.status, made.data)
        self.members('pp')
        run = self.backend._run

        def lost(action, project, actor, args, *rest, **options):
            answer = run(action, project, actor, args, *rest, **options)
            if '--claim' in args:
                raise HttpError(503, 'uncertain', 'Canonical command timed out; outcome may be unknown')
            return answer
        with mock.patch.object(self.backend, '_run', lost):
            answer = self.again()
        self.assertEqual((503, 'uncertain'), (answer.status, answer.data['error']['code']), answer.data)
        self.assertEqual((self.ids['casey'], 1), (self.rows()[0]['assignee'], self.rows()[0]['claims']))

    def again(self):
        return self.claim('casey', self.TASK, key=KEY)

    def is_kept(self):
        answer = self.again()
        self.assertEqual((200, self.ids['casey']), (answer.status, answer.data[0]['assignee'] if answer.status == 200 else message(answer)))
        self.assertEqual(1, self.rows()[0]['claims'])                   # the endpoint's journal answered; no second claim

    def assigned(self):
        claiming.write(self.project, 'assigned', 'ops')

    def test_the_holder_while_the_setting_is_assigned(self):
        self.assigned()
        self.is_kept()

    def test_the_holder_while_the_setting_cannot_be_read(self):
        """A damaged setting reads as ``assigned``: nobody may claim."""
        (self.project / claiming.FILENAME).write_text('{', encoding='utf-8')
        self.is_kept()

    def test_the_holder_of_a_task_that_is_closed_by_now(self):
        self.assigned()
        self.put(status='closed')
        self.is_kept()

    def test_who_does_not_hold_it_is_told_so_by_the_service(self):
        self.assigned()
        self.put(assignee=None, status='open')
        before = self.rows()
        with mock.patch.object(self.backend, 'invoke', wraps=self.backend.invoke) as sent:
            answer = self.again()
        self.assertEqual((409, NOBODY), (answer.status, message(answer)), answer.data)
        self.put(assignee=self.ids['drew'], status='in_progress')
        answer = self.again()
        self.assertEqual((409, 'Task is already claimed by drew'), (answer.status, message(answer)), answer.data)
        self.assertEqual([], sent.call_args_list)
        self.assertEqual(before[0]['claims'], self.rows()[0]['claims'])

    def test_a_dependency_that_was_opened_again_is_still_refused_by_the_endpoint(self):
        """The one guard of the endpoint that answers a holder before its journal does. Nothing is written, and
        the answer is there again when the dependency is closed."""
        self.put(dependencies=[{'issue_id': self.TASK, 'depends_on_id': 'pp-blocker', 'type': 'blocks'}])
        answer = self.again()
        self.assertEqual(422, answer.status, answer.data)
        self.assertIn('Refusing to claim pp-one: Task is blocked by an open dependency: `pp-blocker`', json.dumps(answer.data))
        self.assertEqual(1, self.rows()[0]['claims'])
        rows = self.rows()
        rows[1]['status'] = 'closed'
        self.rows(rows)
        self.is_kept()


class MarkOfAKeptAnswerTests(unittest.TestCase):
    def test_only_the_answer_of_a_write_is_marked(self):
        reply = {'returncode': 0, 'stdout': '[]', 'stderr': '', 'replayed': True}
        for reading in (True, False):
            with self.subTest(reading=reading):
                http_service.WRITTEN.stored = False
                self.assertEqual([], http_service.EndpointBackend._checked(reply, 'bd', reading=reading))
                self.assertEqual(not reading, http_service.WRITTEN.stored)


class InProcessTests(held.Members, fixes.Harness):
    """The backend of the tests and the local preview keeps its results itself, and follows the same rule."""

    def setUp(self):
        super().setUp()
        self.members(self.create_project(self.admin_token(), 'Alpha'))

    def sent(self, title, lost):
        task = self.new(title)
        if lost:
            self.backend.faults['tasks.claim'] = 1
        self.assertEqual(503 if lost else 200, self.claim('casey', task, key=KEY).status)
        return task, self.backend._task(self.pid, task)

    def committed(self):
        return sum(1 for entry in self.service.state['audit']
                   if (entry['action'], entry['outcome']) == ('tasks.claim', 'committed'))

    def refused(self, answer, said, detail=None):
        self.assertEqual((409, said), (answer.status, message(answer)), answer.data)
        self.assertEqual(detail, answer.data['error'].get('detail'))
        self.assertIsNone(answer.headers.get('x-server-time'))

    def test_the_repeat_follows_the_holder(self):
        for lost in (False, True):
            with self.subTest(outcome_unknown=lost):
                task, row = self.sent('kept', lost)
                kept = self.claim('casey', task, key=KEY)
                self.assertEqual((200, self.ids['casey']), (kept.status, kept.data.get('assignee')), kept.data)
                row['assignee'] = self.ids['drew']
                self.refused(self.claim('casey', task, key=KEY), 'Task is already claimed by drew', {'held_by': self.ids['drew']})
                row['assignee'] = None
                self.refused(self.claim('casey', task, key=KEY), NOBODY)

    def test_a_repeat_refused_before_the_record_is_committed(self):
        """No repeat was answered in between, so the answer comes from the result store alone."""
        for holder, said in (('drew', 'Task is already claimed by drew'), (None, NOBODY)):
            with self.subTest(holder=holder):
                task, row = self.sent('taken at once', True)
                row['assignee'], before = self.ids.get(holder), self.committed()
                for _ in range(2):
                    self.refused(self.claim('casey', task, key=KEY), said, {'held_by': self.ids[holder]} if holder else None)
                self.assertEqual(before, self.committed())
                row['assignee'] = self.ids['casey']
                self.assertEqual(200, self.claim('casey', task, key=KEY).status)

    def test_an_answer_that_was_kept_only_after_the_question(self):
        """The first try ends while the repeat is on its way, before the key is reserved or after that. Either way
        the kept answer is judged before anything counts as a success."""
        for step in ('idempotency_reserve', 'claim_gate'):
            for holder, said in (('drew', 'Task is already claimed by drew'), (None, NOBODY)):
                with self.subTest(holder=holder, before=step):
                    task = self.new('ends in between')
                    original, seen = getattr(self.service, step), []

                    def in_between(*args, **options):
                        if not seen:
                            seen.append(True)
                            self.backend.faults['tasks.claim'] = 1
                            seen.append(self.claim('casey', task, key=KEY).status)
                            self.backend._task(self.pid, task)['assignee'] = self.ids.get(holder)
                            seen.append(self.committed())
                        return original(*args, **options)
                    with mock.patch.object(self.service, step, in_between):
                        repeat = self.claim('casey', task, key=KEY)
                    self.assertEqual(503, seen[1])
                    self.refused(repeat, said, {'held_by': self.ids[holder]} if holder else None)
                    self.assertEqual(seen[2], self.committed())

    def test_the_result_of_one_name_is_not_given_to_another(self):
        secret = self.issue_credential(self.tokens['alex'], self.pid, label='w', actor='worker-a')['secret']
        task = self.new('named')

        def send(name):
            for key in self.records('idempotency'):
                self.store.records.delete('idempotency', key)
            return self.request('POST', '%s/%s/claim' % (self.tasks, task), {'actor': name}, token=secret, key=KEY)
        first = send('worker-a/one')
        self.assertEqual(200, first.status, first.data)
        self.backend._task(self.pid, task)['assignee'] = 'worker-a/two'
        answer = send('worker-a/two')
        self.assertEqual((409, 'Idempotency key reused with a different request payload'),
                         (answer.status, message(answer) if answer.status != 200 else answer.data))
        self.refused(send('worker-a/one'), 'Task is already claimed by worker-a/two', {'held_by': 'worker-a/two'})
        key, = self.records('result')
        record = self.store.records.get('result', key)
        record.pop('binding', None)
        self.store.records.put('result', key, record, ttl=600)          # as an older kit stored it
        answer = send('worker-a/two')
        self.assertEqual((200, first.data), (answer.status, answer.data))

    def records(self, kind):
        with sqlite3.connect(str(self.store.records.path)) as connection:
            found = connection.execute('SELECT key FROM records WHERE kind = ?', (kind,)).fetchall()
        connection.close()
        return [row[0] for row in found]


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
                # After an unknown outcome the first refusal comes before any repeat was answered, so before
                # the key's record is committed.
                if not lost:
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
                self.bd('update', task, '--assignee', casey, '--status', 'in_progress', '--json')
                kept = self.claim('casey', task, key=KEY)
                self.assertEqual(200, kept.status, kept.data)
                self.assertIn(casey, json.dumps(kept.data))


for _name in dir(held.RealStackTests):                                  # its own tests run in its own module
    if _name.startswith('test_') and _name not in RealStackTests.__dict__:
        setattr(RealStackTests, _name, None)


if __name__ == '__main__':
    unittest.main()
