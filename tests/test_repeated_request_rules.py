"""A repeated request is answered by who holds it now: the four rules (kittrial-xdik, kittrial-eu96).

1. The holder decides, at one place: inside the claim gate, on a read directly before the write.
2. A kept answer goes out only after a fresh look says that it is still true
   (``test_claim_replay_xdik`` and ``test_repeat_slot_eu96`` hold most of it; here are the rest).
3. A key is freed only when the request that reserved it was refused and nobody else has met it.
4. The audit entry of a canonical write is saved first, then its key is finished.

``ClaimCase`` runs against the strict stub, whose journal is the endpoint's own; ``SlotAndAssignment`` runs
the endpoint in this process over a fake bd.
"""
import contextlib
import inspect
import json
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import http_auth
import http_service
import test_claim_replay_xdik as xdik
import test_repeat_slot_eu96 as eu96
import web_merge_slot
from http_auth import HttpError

message = xdik.message
KEY = xdik.KEY
REUSED = 'Idempotency key reused with a different request payload'
NEEDS_ENDPOINT = eu96.NEEDS_ENDPOINT


def a_day_ago(service, route):
    """The ``committed`` entries of ``route`` are from a day before: entries are timed in whole seconds."""
    for entry in service.state['audit']:
        if (entry['action'], entry['outcome']) == (route, 'committed'):
            entry['time'] = http_auth.now_iso(service._now() - 24 * 60 * 60)


class Ended(BaseException):
    """The process ends here: nothing in the service handles it."""


# ------------------------------------------------------------------------------------------ rule 1
class GivenBackAfterTheFirstReadTests(xdik.AgentCase):
    """The caller holds the task when the request arrives and not any more when it is written."""

    LIMIT = 1

    def claims(self, change, key):
        """One claim of a task that the caller holds; ``change`` happens after the route's first read."""
        self.put(assignee=self.casey, status='in_progress')
        reserve, done = self.service.idempotency_reserve, []

        def then(*args, **options):
            if not done:
                change()
                done.append((self.canonical_root / 'canonical.json').read_text(encoding='utf-8'))
            return reserve(*args, **options)
        with mock.patch.object(self.service, 'idempotency_reserve', then):
            answer = self.claim('casey', self.task, key=key)
        self.assertEqual(done, [(self.canonical_root / 'canonical.json').read_text(encoding='utf-8')])
        return answer

    def refused(self, change, sentence, offers=False):
        """For a new key, and for one whose answer was kept in the journal or in the result store."""
        for way in (None, 'lose_the_answer', 'lose_it_in_the_service'):
            with self.subTest(way=way):
                self.task = self.new('one')
                if way:
                    getattr(self, way)()

                def given_back():
                    self.put(assignee=None, status='open')
                    change()
                answer = self.claims(given_back, KEY)
                self.assertEqual((409, True), (answer.status, sentence in message(answer)), answer.data)
                if not offers:
                    self.assertNotIn('candidates', answer.data['error'].get('detail') or {})
                self.assertEqual(('open', None), self.row())
                self.assertEqual('unknown' if way else None, (self.record() or {}).get('state'))
                self.back()

    def row(self):
        row = next(row for row in self.canonical_rows() if row['id'] == self.task)
        return row['status'], row.get('assignee')

    def back(self):
        pass

    def test_a_record_that_is_no_task(self):
        with mock.patch.object(http_service, 'is_merge_slot', lambda row: 'slot' in (row or {}).get('labels', ())):
            self.refused(lambda: self.put(labels=['slot']), "is the project's merge slot")

    def test_a_requirement_record(self):
        self.refused(lambda: self.put(labels=['requirement']), 'so it cannot be claimed')

    def test_an_open_dependency(self):
        self.refused(self.reopened_dependency, 'Task is blocked by an open dependency')

    @unittest.skipIf(xdik.fcntl is None, 'the write of the setting needs fcntl (POSIX-only)')
    def test_the_setting_assigned(self):
        self.back = lambda: self.set_claiming('open')
        self.refused(lambda: self.set_claiming('assigned'), xdik.claiming.CLAIM_REFUSAL)

    def test_the_limit_of_an_agent(self):
        def full():
            self.other = self.new('another')
            self.put(self.other, assignee=self.casey, status='in_progress')
        self.back = lambda: self.put(self.other, assignee=None, status='open')
        self.refused(full, 'its limit is 1', offers=True)

    def test_given_to_somebody_else(self):
        answer = self.claims(lambda: self.put(assignee=self.drew), KEY)
        self.assertEqual((409, 'Task is already claimed by drew'), (answer.status, message(answer)), answer.data)
        self.assertIsNone(self.record())

    def test_a_task_that_the_caller_got_after_the_first_read(self):
        """The other way round: the read inside the gate says that it is the caller's, and nothing is asked."""
        self.put(assignee=None, status='open')
        reserve = self.service.idempotency_reserve

        def then(*args, **options):
            self.put(assignee=self.casey, status='in_progress', labels=['requirement'])
            return reserve(*args, **options)
        with mock.patch.object(self.service, 'idempotency_reserve', then):
            answer = self.claim('casey', self.task, key=KEY)
        self.assertEqual(200, answer.status, answer.data)

    def test_an_open_task_of_the_caller_is_a_new_claim(self):
        self.put(assignee=self.casey, status='open')
        self.reopened_dependency()
        answer = self.claim('casey', self.task, key=KEY)
        self.assertEqual((409, True), (answer.status, 'open dependency' in message(answer)), answer.data)

    def test_a_row_that_cannot_be_read_inside_the_gate_is_an_error(self):
        get_task = self.backend.get_task
        for row in (None, [], 'text'):
            with self.subTest(row=row):
                reads = []

                def read(*args):
                    reads.append(True)
                    return get_task(*args) if len(reads) == 1 else row
                with mock.patch.object(self.backend, 'get_task', read):
                    answer = self.claim('casey', self.task)
                self.assertEqual((503, 2), (answer.status, len(reads)), answer.data)
                self.assertEqual(('open', None), self.row())

    def test_a_held_row_without_a_status_is_asked_the_checks_of_a_new_claim(self):
        def limit():
            asked = mock.patch.object(http_service.ApiHandler, '_refuse_claim_over_limit',
                                      side_effect=http_auth.conflict('the limit was asked'))
            asked.start()
            self.addCleanup(asked.stop)
        for change, sentence in ((lambda: self.put(labels=['requirement']), 'so it cannot be claimed'),
                                 (self.reopened_dependency, 'Task is blocked by an open dependency'),
                                 (limit, 'the limit was asked')):
            with self.subTest(sentence=sentence):
                self.task = self.new('one')
                change()
                self.put(assignee=self.casey, status=None)
                answer = self.claim('casey', self.task)
                self.assertEqual((409, True), (answer.status, sentence in message(answer)), answer.data)

    def test_a_claim_reads_the_task_twice_and_no_more(self):
        with mock.patch.object(self.backend, 'get_task', wraps=self.backend.get_task) as read:
            self.assertEqual(200, self.claim('casey', self.task, key=KEY).status)
        self.assertEqual(2, read.call_count)


# ------------------------------------------------------------------------------------------ rule 3
class KeyTests(xdik.Case):
    """When a key is freed, and whose answer it takes."""

    def send(self, text, key=KEY):
        return self.request('PATCH', '%s/%s' % (self.tasks, self.task), {'title': text},
                            token=self.tokens['alex'], key=key)

    def titled(self, answer):
        row = answer.data[0] if isinstance(answer.data, list) else answer.data
        return row.get('title', row)

    def title(self):
        return next(row['title'] for row in self.canonical_rows() if row['id'] == self.task)

    def key_record(self):
        with sqlite3.connect(str(self.store.records.path)) as connection:
            found = connection.execute("SELECT payload FROM records WHERE kind = 'idempotency'").fetchall()
        connection.close()
        found = [json.loads(payload) for payload, in found]
        found = [record for record in found if record['route'].startswith('tasks.update ')]
        return found[0] if found else None

    def test_the_first_is_refused_while_the_second_still_runs(self):
        invoke, second_runs, first_ended, calls, other, answers = (
            self.backend.invoke, threading.Event(), threading.Event(), [], [], {})

        def invoked(route, *args, **options):
            if route != 'tasks.update':
                return invoke(route, *args, **options)
            calls.append(route)
            if len(calls) == 1:
                other.append(threading.Thread(target=lambda: answers.update(second=self.send('X'))))
                other[0].start()
                self.assertTrue(second_runs.wait(20))
                raise http_auth.conflict('refused')
            second_runs.set()
            self.assertTrue(first_ended.wait(20))
            return invoke(route, *args, **options)
        with mock.patch.object(self.backend, 'invoke', invoked):
            first = self.send('X')
            between = self.key_record()
            third = self.send('Y')                                      # while the second is on its way
            first_ended.set()
            other[0].join(30)
        second = answers['second']
        self.assertEqual((409, 'unknown'), (first.status, between and between['state']), first.data)
        self.assertEqual((409, REUSED), (third.status, message(third)), third.data)
        self.assertEqual(200, second.status, second.data)
        kept = self.key_record()
        self.assertEqual(('committed', second.data), (kept['state'], kept['response']))
        fourth = self.send('Y')
        self.assertEqual((409, REUSED), (fourth.status, message(fourth)), fourth.data)
        self.assertEqual((200, second.data), (self.send('X').status, self.send('X').data))
        self.assertEqual('X', self.title())

    def after_the_write(self, error):
        invoke = self.backend.invoke

        def failing(route, *args, **options):
            answer = invoke(route, *args, **options)
            if route == 'tasks.update':
                raise error
            return answer
        return mock.patch.object(self.backend, 'invoke', failing)

    def test_an_error_after_the_write_does_not_free_the_key(self):
        for number, (error, status) in enumerate((
                (RuntimeError('broken'), 500), (OSError('no space'), 500),
                (http_auth.conflict('a later step was refused'), 409),
                (HttpError(503, 'unavailable', 'a later step could not be read'), 503))):
            with self.subTest(error=repr(error)):
                self.raw("DELETE FROM records WHERE kind = 'idempotency'")
                self.task = self.new('t%d' % number)
                with self.after_the_write(error):
                    self.assertEqual(status, self.send('X').status)
                self.assertEqual('unknown', (self.key_record() or {}).get('state'))
                other = self.send('Y')
                self.assertEqual((409, REUSED), (other.status, message(other)), other.data)
                again = self.send('X')
                self.assertEqual((200, 'X'), (again.status, self.titled(again)))
                self.assertEqual('X', self.title())

    def test_an_error_before_the_write_that_is_no_refusal_does_not_free_it_either(self):
        for number, error in enumerate((HttpError(503, 'unavailable', 'not now'),
                                        http_service.EndpointBackend._unread())):      # "nothing was changed"
            with self.subTest(error=str(error)):
                self.task = self.new('t%d' % number)
                self.raw("DELETE FROM records WHERE kind = 'idempotency'")
                with mock.patch.object(self.backend, 'invoke', side_effect=error):
                    self.assertEqual(503, self.send('X').status)
                self.assertEqual('unknown', (self.key_record() or {}).get('state'))
                self.assertEqual(200, self.send('X').status)

    def test_a_refusal_frees_the_key(self):
        with mock.patch.object(self.backend, 'invoke', side_effect=http_auth.conflict('no')):
            self.assertEqual(409, self.send('X').status)
        self.assertIsNone(self.key_record())
        self.assertEqual(200, self.send('Y').status)

    def test_a_route_that_is_not_canonical_frees_it_as_before(self):
        """There an unknown key would let the effect run a second time."""
        path = '/v1/projects/%s/members/%s' % (self.pid, self.drew)
        send = lambda role: self.request('PUT', path, {'role': role}, token=self.tokens['alex'], key=KEY)
        set_member = self.service.set_member

        def broken(*args, **options):
            set_member(*args, **options)
            raise RuntimeError('broken')
        with mock.patch.object(self.service, 'set_member', broken):
            self.assertEqual(500, send('viewer').status)
        self.assertEqual(200, send('coordinator').status)

    def test_the_row_of_another_request_in_the_result_store(self):
        self.assertEqual(200, self.send('X').status)
        with sqlite3.connect(str(self.store.records.path)) as connection:
            rows = connection.execute("SELECT key, payload FROM records WHERE kind = 'result'").fetchall()
        connection.close()
        (key, payload), = [row for row in rows if '"title": "X"' in row[1] or '"title":"X"' in row[1]]
        payload = json.loads(payload)
        self.assertEqual(self.key_record()['request_hash'], payload.get('request_hash'))
        self.raw("DELETE FROM records WHERE kind = 'idempotency'")
        other = self.send('Y')                                          # its key is gone; the row says whose it is
        self.assertEqual((409, REUSED), (other.status, message(other)), other.data)
        self.assertIsNone(self.key_record())
        payload.pop('request_hash')                                     # as an older kit stored it
        self.raw("UPDATE records SET payload = ? WHERE kind = 'result' AND key = ?", json.dumps(payload), key)
        again = self.send('X')
        self.assertEqual((200, 'X'), (again.status, self.titled(again)))
        self.assertEqual('X', self.title())

    def test_the_end_of_a_key_belongs_to_its_own_request(self):
        self.assertIn('body_hash', inspect.signature(self.service.idempotency_commit).parameters)
        alex = self.service.authenticate(self.tokens['alex'])
        reserve = lambda body, canonical=True: self.service.idempotency_reserve(
            alex, self.pid, 'route', 'k-1', body, canonical=canonical)
        read = lambda: self.store.records.get('idempotency', digest)
        kind, digest, _ = reserve('one')
        self.assertEqual(('new', 'in_progress'), (kind, read()['state']))
        self.service.idempotency_commit(digest, 200, 'of another', body_hash='two')
        self.assertEqual('in_progress', read()['state'])
        self.assertEqual('reconcile', reserve('one')[0])
        self.assertEqual('unknown', read()['state'])
        self.service.idempotency_release(digest)
        self.assertEqual('unknown', read()['state'])
        self.service.idempotency_commit(digest, 200, 'mine', body_hash='one')
        self.service.idempotency_commit(digest, 200, 'later', body_hash='one')
        self.service.idempotency_unknown(digest)
        self.service.idempotency_release(digest)
        self.assertEqual(('committed', 'mine'), (read()['state'], read()['response']))
        self.assertEqual(('replay', 200, 'mine'), reserve('one'))

    def test_a_key_that_is_not_canonical_stays_in_progress_when_a_second_request_meets_it(self):
        alex = self.service.authenticate(self.tokens['alex'])
        _kind, digest, _ = self.service.idempotency_reserve(alex, self.pid, 'route', 'k-1', 'one')
        with self.assertRaises(HttpError) as refused:
            self.service.idempotency_reserve(alex, self.pid, 'route', 'k-1', 'one')
        self.assertEqual(409, refused.exception.status)
        self.assertEqual('in_progress', self.store.records.get('idempotency', digest)['state'])
        self.service.idempotency_release(digest)
        self.assertIsNone(self.store.records.get('idempotency', digest))


# ------------------------------------------------------------------------------------------ rule 4
class EntryFirst:
    """One entry on disk, whatever fails at the end. ``send`` is the request, ``ROUTE`` its route."""

    OK = 200

    def on_disk(self, outcome='committed'):
        state = json.loads(Path(self.the_service().store.path).read_text(encoding='utf-8'))
        return [entry for entry in state['audit'] if (entry['action'], entry['outcome']) == (self.ROUTE, outcome)]

    def key_state(self):
        with sqlite3.connect(str(self.the_service().store.records.path)) as connection:
            found = connection.execute("SELECT payload FROM records WHERE kind = 'idempotency'").fetchall()
        connection.close()
        return [record['state'] for record in (json.loads(payload) for payload, in found)
                if record['route'].startswith(self.ROUTE + ' ')]

    def is_uncertain(self, answer):
        self.assertEqual((503, 'uncertain'), (answer.status, (answer.data.get('error') or {}).get('code')), answer.data)
        self.assertIsNone(answer.headers.get('x-server-time'))

    def settles(self):
        for _ in range(2):
            answer = self.send()
            self.assertEqual(self.OK, answer.status, answer.data)
            entries = self.on_disk()
            self.assertEqual((1, ['committed']), (len(entries), self.key_state()))
        self.assertRegex(entries[0].get('operation_id') or '', '^[0-9a-f]{64}$')
        return entries[0]

    def full(self, once):
        """The save that would write the ``committed`` entry fails; or every save from then on."""
        store, failed = self.the_service().store, []
        write = store._write

        def failing():
            entries = [entry for entry in store.state['audit'] if entry['action'] == self.ROUTE
                       and entry['outcome'] == 'committed']
            if (entries and not failed) or (failed and not once):
                failed.append(True)
                raise OSError('no space')
            return write()
        return mock.patch.object(store, '_write', failing)

    def test_the_entry_cannot_be_saved(self):
        with self.full(once=True):
            answer = self.send()
        self.is_uncertain(answer)
        self.assertEqual(([], ['unknown']), (self.on_disk(), self.key_state()))
        self.assertEqual([], [entry for entry in self.the_service().state['audit']
                              if (entry['action'], entry['outcome']) == (self.ROUTE, 'committed')])
        self.settles()

    def test_nothing_can_be_saved_from_then_on(self):
        with self.full(once=False):
            self.is_uncertain(self.send())
            self.is_uncertain(self.send())
        self.assertEqual(([], ['unknown']), (self.on_disk(), self.key_state()))
        self.settles()

    def test_the_whole_state_cannot_be_saved_after_the_write(self):
        """Also the save with which the endpoint's answer is kept fails, before the entry is there."""
        store, backend = self.the_service().store, self.the_backend()
        run, write, sent = backend._run, store._write, []

        def ran(*args, **options):
            answer = run(*args, **options)
            if options.get('route') == self.ROUTE:
                sent.append(True)
            return answer

        def failing():
            if sent:
                raise OSError('no space')
            return write()
        with mock.patch.object(backend, '_run', ran), mock.patch.object(store, '_write', failing):
            self.is_uncertain(self.send())
        self.assertEqual([True], sent)
        self.settles()

    def test_the_key_cannot_be_finished(self):
        service = self.the_service()
        broken = sqlite3.OperationalError('disk I/O error')
        with mock.patch.object(service, 'idempotency_commit', side_effect=broken):
            self.is_uncertain(self.send())
            self.assertEqual((1, ['unknown']), (len(self.on_disk()), self.key_state()))
            self.is_uncertain(self.send())
        self.assertEqual((1, ['unknown']), (len(self.on_disk()), self.key_state()))
        self.settles()

    def test_neither_can_the_key_be_set_to_unknown(self):
        service = self.the_service()
        broken = sqlite3.OperationalError('disk I/O error')
        with mock.patch.object(service, 'idempotency_commit', side_effect=broken), \
                mock.patch.object(service, 'idempotency_unknown', side_effect=broken):
            self.is_uncertain(self.send())
        self.assertEqual((1, ['in_progress']), (len(self.on_disk()), self.key_state()))
        self.settles()

    def test_the_process_ends_between_entry_and_key(self):
        service = self.the_service()
        with mock.patch.object(service, 'idempotency_commit', side_effect=Ended()), \
                mock.patch.object(self.the_server(), 'handle_error', lambda *_: None):
            with self.assertRaises(Exception):
                self.send()                                             # no answer: the connection ends
        self.assertEqual((1, ['in_progress']), (len(self.on_disk()), self.key_state()))
        service.store.state = service.store._load()                     # what a new process reads
        self.settles()

    def test_the_record_of_the_key_cannot_be_read_at_the_end(self):
        """Then nobody can say whose an older entry is: 503, no entry, and the repeat writes it."""
        records, finish, ends = self.the_service().store.records, http_service.written_at, []
        get = records.get

        def ending(which):
            ends.append(True)
            return finish(which)

        def read(kind, key):
            if ends and kind == 'idempotency':
                raise sqlite3.OperationalError('disk I/O error')
            return get(kind, key)
        with mock.patch.object(http_service, 'written_at', ending), mock.patch.object(records, 'get', read):
            self.is_uncertain(self.send())
        self.assertEqual(([], ['in_progress']), (self.on_disk(), self.key_state()))
        self.settles()

    def test_a_kept_answer_finds_its_entry_however_old_it_is(self):
        """The key's record is gone and a new one is made: the entry of the write is older than it."""
        self.assertEqual(self.OK, self.send().status)
        a_day_ago(self.the_service(), self.ROUTE)
        with sqlite3.connect(str(self.the_service().store.records.path)) as connection:
            connection.execute("DELETE FROM records WHERE kind = 'idempotency'")
        connection.close()
        self.settles()

    def test_two_at_once(self):
        """Both have written, and both arrive at the end: one entry, and both get the answer."""
        service, both, answers = self.the_service(), threading.Barrier(2, timeout=30), []
        finish = http_service.written_at

        def together(which):
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait()
            return finish(which)
        with mock.patch.object(http_service, 'written_at', together):
            threads = [threading.Thread(target=lambda: answers.append(self.send())) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual([self.OK] * 2, [answer.status for answer in answers], [answer.data for answer in answers])
        self.assertEqual(1, len(self.on_disk()))
        self.assertIs(service, self.the_service())
        self.settles()

    def test_the_fields_of_a_request_are_cleared(self):
        """On every way out: an answer, a kept answer, and an error."""
        mutate, left = http_service.ApiHandler._mutate, []

        def seen(handler, *args, **options):
            try:
                return mutate(handler, *args, **options)
            finally:
                left.append(dict(http_service.WRITTEN.__dict__))
        with mock.patch.object(http_service.ApiHandler, '_mutate', seen):
            with self.full(once=True):
                self.send()
            self.send()
            self.send()
        self.assertEqual([{}] * 3, left)


class StubEntry(EntryFirst):
    def test_the_entry_has_the_identity_of_the_endpoints_operation(self):
        entry = self.settles()
        with sqlite3.connect(str(self.journal())) as connection:
            found = connection.execute('SELECT operation_id FROM operations WHERE route = ?', (self.ROUTE,)).fetchall()
        connection.close()
        self.assertEqual([(entry['operation_id'],)], found)

    def test_two_at_once_within_one_second(self):
        """The entry of the first is then as old as the record of the key, and it counts."""
        now = self.service._now()
        with mock.patch.object(self.service, '_now', lambda: now):
            self.test_two_at_once()

    def the_service(self):
        return self.service

    def the_backend(self):
        return self.backend

    def the_server(self):
        return self.httpd


class ClaimEntryTests(StubEntry, xdik.AgentCase):
    ROUTE = 'tasks.claim'

    def send(self):
        return self.claim('casey', self.task, key=KEY)

    def test_the_wake_receipt_is_taken_back_with_the_entry(self):
        self.watch()
        before = json.dumps(self.service.state['wake_requests'], sort_keys=True)
        with self.full(once=True):
            self.is_uncertain(self.send())
        self.assertEqual(before, json.dumps(self.service.state['wake_requests'], sort_keys=True))
        self.settles()
        self.assertIn('first_write_at', self.service.state['wake_requests']['wake-1'])

    def test_a_full_audit_is_as_it_was_after_a_failed_save(self):
        """The new entry pushes the oldest one out; both changes are taken back."""
        with mock.patch.object(http_auth, 'AUDIT_LIMIT', len(self.service.state['audit'])):
            before = list(self.service.state['audit'])
            with self.full(once=True), mock.patch.object(http_service.ApiHandler, '_uncertain', create=True,
                                                         side_effect=HttpError(503, 'uncertain', 'x')):
                self.assertEqual(503, self.send().status)
            self.assertEqual(before, self.service.state['audit'])


class UpdateEntryTests(StubEntry, xdik.AgentCase):
    ROUTE = 'tasks.update'

    def send(self):
        return self.request('PATCH', '%s/%s' % (self.tasks, self.task), {'title': 'Done'},
                            token=self.tokens['alex'], key=KEY)


class KeyUsedAgainTests(xdik.Case):
    """A key whose records have run out makes a new write, and that write gets an entry of its own."""

    def entries(self, route):
        state = json.loads(Path(self.store.path).read_text(encoding='utf-8'))
        return [entry for entry in state['audit'] if (entry['action'], entry['outcome']) == (route, 'committed')]

    def run_out(self, route):
        """The end of what the service keeps for the key is over, and its entry is as old as that says."""
        a_day_ago(self.service, route)
        self.assertGreater(self.raw('UPDATE records SET expires_confirmed = 1'), 0)

    def test_the_first_identity_of_a_request_stays(self):
        self.addCleanup(http_service.WRITTEN.__dict__.clear)
        http_service.WRITTEN.__dict__.clear()
        for noted in (None, 'first', 'second'):
            http_service.note_operation(noted)
        self.assertEqual('first', http_service.WRITTEN.operation)

    def test_a_snooze(self):
        writes = []

        def snooze(_project, _principal, body, _actor, actor_display=None):
            writes.append(body['task'])
            return {'task': body['task'], 'comment_id': 'c%d' % len(writes)}

        def send(task):
            answer = self.request('POST', '/v1/projects/%s/waiting/snooze' % self.pid, {'task': task, 'episode_id': 'e1'},
                                  token=self.tokens['alex'], key='snooze-key-00000001')
            self.assertEqual(201, answer.status, answer.data)
        with mock.patch.object(self.backend, 'waiting_snooze', snooze):
            send('one')
            self.run_out('waiting.snooze')
            for _ in range(2):                                          # the second time as a repeat
                send('two')
                self.assertEqual(['one', 'two'], writes)
                self.assertEqual(['task one', 'task two'], [entry['reason'] for entry in self.entries('waiting.snooze')])

    def test_a_claim(self):
        """Its row in the endpoint's journal and the one in the result store have run out too."""
        first = self.first()
        self.run_out('tasks.claim')
        with sqlite3.connect(str(self.journal())) as connection:
            self.assertGreater(connection.execute('DELETE FROM operations').rowcount, 0)
        connection.close()
        self.put(assignee=None, status='open')
        for _ in range(2):                                              # the second time as a repeat
            again = self.again()
            self.assertEqual(200, again.status, again.data)
            self.assertEqual(('in_progress', self.casey), self.held(self.task))
            self.assertEqual(2, len(self.entries('tasks.claim')))
        self.assertEqual(first.data[0]['id'], again.data[0]['id'])


class InProcessEntry(EntryFirst):
    def the_service(self):
        return self.harness.service

    def the_backend(self):
        return self.harness.backend

    def the_server(self):
        return self.harness.httpd

    def test_two_at_once(self):
        # The endpoint runs in this process, over patches that only one call at a time may set.
        backend, one_at_a_time = self.the_backend(), threading.Lock()
        runner = backend.runner

        def run(**request):
            with one_at_a_time:
                return runner(**request)
        with mock.patch.object(backend, 'runner', run):
            super().test_two_at_once()


@NEEDS_ENDPOINT
class SlotEntryTests(InProcessEntry, eu96.SlotCase):
    def send(self):
        return self.take()

    def test_what_the_entry_says(self):
        entry = self.settles()
        self.assertEqual((self.one, eu96.TASK, None, self.one),
                         (entry['actor'], entry['task_id'], entry['holder_before'], entry['holder_after']))

    def test_a_denied_write_leaves_one_entry(self):
        audit = self.harness.service.state['audit']
        before = len(audit)
        with mock.patch.object(self.harness.backend, 'invoke', side_effect=http_auth.forbidden('no')):
            self.assertEqual(403, self.send().status)
        self.assertEqual([(self.ROUTE, 'denied')], [(entry['action'], entry['outcome']) for entry in audit[before:]])

    def test_a_release_ends_in_the_same_way(self):
        self.assertEqual(200, self.take().status)
        self.ROUTE = 'merge-slot.release'
        self.send = lambda: self.harness.request('POST', '/v1/projects/pp/merge-slot/release', {}, token=self.first,
                                                 key='release-key-00000001')
        with self.full(once=False):
            self.is_uncertain(self.send())
        self.settles()

    def test_the_row_of_another_request_in_the_result_store(self):
        self.lose_the_record(self.take)
        records = self.harness.service.store.records
        with sqlite3.connect(str(records.path)) as connection:
            (key, payload), = connection.execute("SELECT key, payload FROM records WHERE kind = 'result'").fetchall()
        connection.close()
        row = json.loads(payload)
        for given, status in ((dict(row, request_hash='0' * 64), 409),
                              ({name: value for name, value in row.items() if name != 'request_hash'}, 200)):
            with self.subTest(status=status):
                records.put('result', key, given, ttl=600)
                answer = self.take()
                self.assertEqual(status, answer.status, answer.data)
                if status == 409:
                    self.assertEqual(REUSED, message(answer))


@NEEDS_ENDPOINT
class AssignmentEntryTests(InProcessEntry, eu96.AssignCase):
    def send(self):
        return self.assign()


# ------------------------------------------------------------------------------------------ rule 2, the open points
@NEEDS_ENDPOINT
class KeptAssignmentTests(eu96.AssignCase):
    """A kept answer that does not say who got the task is never sent out."""

    NOT_KEPT = ('The stored answer to this assignment does not say who got the task, so it is not sent again. '
                'Look at the task; to assign it, send a new assignment with a new Idempotency-Key.')

    def change(self, answer):
        """What each store has kept says ``answer``; the journal is changed on its way."""
        path = self.harness.service.store.records.path
        with sqlite3.connect(str(path)) as connection:
            for kind, key, payload in connection.execute('SELECT kind, key, payload FROM records').fetchall():
                record = json.loads(payload)
                if kind == 'result':
                    record['result'] = answer
                elif record.get('state') == 'committed' and record['route'].startswith('tasks.assign'):
                    record['response'] = answer
                connection.execute('UPDATE records SET payload = ? WHERE kind = ? AND key = ?', (json.dumps(record), kind, key))
        connection.close()
        backend = self.harness.backend
        run = backend._run

        def ran(action, *args, **options):
            found = run(action, *args, **options)
            return answer if options.get('route') == self.ROUTE else found
        return mock.patch.object(backend, '_run', ran)

    def test_on_each_way(self):
        def body(way):
            for number, answer in enumerate(({'changed': True}, {'assignee': None}, {'assignee': ''}, {'assignee': 7}, ['x'])):
                with self.subTest(answer=answer):
                    key = 'assign-key-%09d' % number
                    self.row['assignee'] = None
                    send = lambda: self.assign('coord-one', key=key)
                    way(send)
                    with self.change(answer):
                        for _ in range(2):
                            said = send()
                            self.assertEqual((409, self.NOT_KEPT), (said.status, message(said)), said.data)
                            self.assertIsNone(said.headers.get('x-server-time'))
        self.on_each_way(body)


@NEEDS_ENDPOINT
class OtherHolderTests(eu96.SlotCase):
    """The slot as a repeated acquire reads it."""

    TARGET = 'x' * 200

    def other_holder(self):
        return web_merge_slot.other_holder(self.native, self.project, self.one, eu96.TASK, self.TARGET, None)

    def test_the_second_read_of_the_context_is_an_error_too(self):
        self.native.holder = self.one
        self.put_context(self.one, target=self.TARGET)
        self.assertIsNone(self.other_holder())
        read = web_merge_slot._read_context
        for broken in (OSError('gone'), ValueError('bad'), {'holder': self.one}):
            with self.subTest(second_read=repr(broken)):
                reads = []

                def second(path):
                    reads.append(True)
                    if len(reads) == 1:
                        return read(path)
                    if isinstance(broken, Exception):
                        raise broken
                    return broken
                refused = None
                with mock.patch.object(web_merge_slot, '_read_context', second):
                    try:
                        self.other_holder()
                    except Exception as error:
                        refused = error
                self.assertIsInstance(refused, web_merge_slot.SlotError)
                self.assertEqual((503, 2), (refused.status, len(reads)))

    def test_a_state_that_contradicts_itself_is_an_error(self):
        for available, holder in ((True, self.one), (False, None)):
            with self.subTest(available=available), \
                    mock.patch.object(web_merge_slot, 'snapshot', lambda *_: dict(
                        available=available, holder=holder, context=None)), \
                    self.assertRaises(web_merge_slot.SlotError) as refused:
                self.other_holder()
            self.assertEqual(503, refused.exception.status)

    def test_the_target_of_a_question_is_checked(self):
        for target in (7, '', 'a\x00b', 'x' * 161):
            with self.subTest(target=target), self.assertRaises(web_merge_slot.SlotError) as refused:
                web_merge_slot.validate({'operation': 'gate-check', 'task': eu96.TASK, 'target': target})
            self.assertEqual(422, refused.exception.status)


if __name__ == '__main__':
    unittest.main()
