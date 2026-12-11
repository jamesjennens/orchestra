"""The blocking coordinator wait over HTTP (kittrial-5bb.457): timeout, comment wakes, caps, authority."""
import contextlib
import http.client
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import http_service
import waiting
import test_coordinator_grant as grants

WAIT = '/v1/agents/me/wait?form=coordinator'


def wait_until(predicate, timeout, interval=0.01):
    """kittrial-5bb.647: poll a predicate the code under test makes true, never a fixed sleep."""
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return True
        time.sleep(interval)
    return False


class ServerClock:
    """kittrial-5bb.647: an injectable clock for the server's wait loop, and nothing else.

    The blocking wait measures its soft bound with ``time.monotonic`` and sleeps in
    ``_sleep_unless_gone``. A test that wants the loop's SCHEDULE (how many passes started,
    where the bound fell) used to sleep for real on the test side and add slack for a loaded
    host. This clock gives the server thread a virtual monotonic time that only the test
    advances, so the schedule is a fact the test computes, not a race against a scheduler.
    ``time.sleep`` is NOT patched (so ``subprocess.Popen._wait`` or backend helpers never
    perturb the virtual clock); simulated read costs advance the clock explicitly, backend
    reads run under ``real_time()``, and ``_sleep_unless_gone`` charges its pause virtually.
    Thread-local, so the test's own ``time`` and every other request are the real thing.
    """

    def __init__(self):
        self.local = threading.local()
        self.lock = threading.Lock()
        self.now = 1000.0          # virtual monotonic time on the server thread
        self.sleeps = []           # every virtual sleep the server asked for

    def install(self, test):
        """Route ``time.monotonic`` through this clock; undone by ``test``.

        The clock turns itself on for the thread that enters the coordinator wait route
        (``_agent_coordinator_wait``) and turns off on exit, so the route's very first
        ``monotonic`` - the one ``began`` and the deadline come from - is already virtual
        and the whole schedule is measured on one clock.
        """
        real_monotonic = time.monotonic
        clock = self

        def monotonic():
            if getattr(clock.local, 'virtual', False):
                return clock.now
            return real_monotonic()

        real_route = http_service.ApiHandler._agent_coordinator_wait

        def route(handler, *args, **kwargs):
            clock.enter()
            try:
                return real_route(handler, *args, **kwargs)
            finally:
                clock.leave()

        for patcher in (mock.patch.object(time, 'monotonic', monotonic),
                        mock.patch.object(http_service.ApiHandler, '_agent_coordinator_wait', route)):
            patcher.start()
            test.addCleanup(patcher.stop)

    def enter(self):
        """Turn on virtual monotonic time for the current thread (the wait handler)."""
        self.local.virtual = True

    def leave(self):
        """Restore real monotonic time for the current thread."""
        self.local.virtual = False

    @contextlib.contextmanager
    def real_time(self):
        """Run a real backend read on real monotonic time so internal I/O never sees virtual time."""
        was = getattr(self.local, 'virtual', False)
        self.local.virtual = False
        try:
            yield
        finally:
            self.local.virtual = was

    def advance(self, seconds):
        """Advance the virtual clock by ``seconds`` without spending wall time."""
        with self.lock:
            self.now += max(seconds, 0.0)

    def charge(self, seconds):
        """Account a wait-loop pause to the virtual clock without spending wall time."""
        with self.lock:
            self.sleeps.append(seconds)
            self.now += max(seconds, 0.0)


class BlockingWaitTests(grants.Grants):
    def setUp(self):
        super().setUp()
        self.assertEqual(200, self.grant().status)
        patcher = mock.patch.multiple(http_service.ApiHandler, WAIT_INTERVAL=0.2)
        patcher.start()
        self.addCleanup(patcher.stop)

    def wait(self, token=None, query=''):
        return self.request('GET', WAIT + query, token=token or self.agent)

    def baseline(self, token=None, comments=True):
        answer = self.wait(token, '&comments=others' if comments else '')
        self.assertEqual(200, answer.status, answer.data)
        return answer.data

    def comment(self, token, task, text='a comment'):
        made = self.request('POST', self.base(task) + '/comments', {'text': text}, token=token)
        self.assertEqual(201, made.status, made.data)
        return made.data

    def new_task(self, title='unassigned'):
        return self.request('POST', '/v1/projects/%s/tasks' % self.project, {'title': title},
                            token=self.admin).data['id']

    def in_thread(self, call):
        box = {}

        def run():
            box['started'] = time.monotonic()
            box['answer'] = call()
            box['seconds'] = time.monotonic() - box['started']
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 20)
        return thread, box

    def sleep_gate(self):
        """kittrial-5bb.647: hold the wait loop on its first sleep until the test releases it.

        Nothing is held while the loop is in ``_sleep_unless_gone``: a comment, note,
        grant revocation or credential disable has to land THERE to be seen at the next
        pass. Holding the first sleep on an event removes both wall-clock races:
        - the test never acts before pass 1 finishes (the old ``time.sleep(0.5)`` race),
        - a slow pass 1 under load never turns ``4 * cost`` into an 8+ s real sleep that
          blows ``join`` or wall-clock bounds.

        Returns ``(entered, release, seen)``. Any unexpected subsequent sleep delegates to
        the real ``_sleep_unless_gone`` so a broken server cannot spin.
        """
        entered = threading.Event()
        release = threading.Event()
        real = http_service.ApiHandler._sleep_unless_gone
        seen = []

        def observed(handler, seconds):
            seen.append(seconds)
            if len(seen) == 1:
                entered.set()
                return release.wait(20)
            return real(handler, seconds)
        patcher = mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', observed)
        patcher.start()
        self.addCleanup(patcher.stop)
        return entered, release, seen

    def clock_sleeps(self, clock):
        """kittrial-5bb.647: charge each ``_sleep_unless_gone`` pause to ``clock``."""
        seen = []

        def observed(handler, seconds):
            seen.append(seconds)
            clock.charge(seconds)
            return True        # the client is still there: a full virtual sleep
        patcher = mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', observed)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_a_comment_by_another_actor_wakes_unassigned_task_included_and_own_never_does(self):
        task = self.new_task()
        before = self.baseline()
        self.assertEqual([], before['comments'])
        self.comment(self.agent, task, 'my own')
        self.assertEqual(before['fingerprint'], self.baseline()['fingerprint'])
        # Another actor of the SAME person: the account, not the agent.
        self.comment(self.tokens['cora'], task, 'the person')
        after = self.baseline()
        self.assertNotEqual(before['fingerprint'], after['fingerprint'])
        self.assertEqual([task], [row['task'] for row in after['comments']])
        self.assertNotIn('the person', json.dumps(after))
        self.comment(self.tokens['carl'], task, 'a worker')
        self.assertEqual(2, len(self.baseline()['comments']))

    def test_the_client_comments_flag_wakes_the_live_route_only_for_a_plain_comment_by_another(self):
        """kittrial-5bb.506: the query is the one the CLIENT's own argv produces, sent for real."""
        import lane_state
        import client
        def query_for(argv):
            flags = waiting.read_args(waiting.parse_client_args(argv))
            return '&comments=others' if '--comments-others' in flags else ''
        def fingerprint(query):
            answer = self.wait(None, query)
            self.assertEqual(200, answer.status, answer.data)
            return answer.data['fingerprint']
        with_flag = query_for(['--coordinator', '--comments'])
        without_flag = query_for(['--coordinator'])
        self.assertEqual('&comments=others', with_flag)
        self.assertEqual('', without_flag)
        task = self.new_task()
        start = fingerprint(with_flag)
        self.comment(self.agent, task, 'my own')
        self.assertEqual(start, fingerprint(with_flag))
        refused = self.request('POST', self.base(task) + '/comments',
                               {'text': lane_state.PREFIX + '{}'}, token=self.tokens['carl'])
        self.assertEqual(422, refused.status, refused.data)
        self.assertEqual(start, fingerprint(with_flag))
        self.comment(self.tokens['carl'], task, 'a plain comment')
        self.assertNotEqual(start, fingerprint(with_flag))
        plain_start = fingerprint(without_flag)
        self.comment(self.tokens['carl'], task, 'another plain comment')
        self.assertEqual(plain_start, fingerprint(without_flag))

    def test_newest_twenty_pointers_and_machine_records_do_not_wake(self):
        task = self.new_task()
        for number in range(23):
            self.comment(self.tokens['carl'], task, 'c%d' % number)
        pointers = self.baseline()['comments']
        self.assertEqual(waiting.COMMENT_POINTER_LIMIT, len(pointers))
        import lane_state
        quiet = self.baseline()
        self.assertTrue(lane_state.is_record(lane_state.PREFIX + '{}'))
        self.assertEqual([], waiting.comment_pointers(
            [{'id': 't', 'comments': [{'id': '1', 'author': 'x', 'text': lane_state.PREFIX + '{}'}]}], 'me'))
        self.assertEqual(quiet['fingerprint'], self.baseline()['fingerprint'])

    def test_comment_scope_distinguishes_sublabels_and_prefix_lookalikes(self):
        rows = [{'id': 't', 'comments': [
            {'id': str(i), 'author': author, 'text': 'ordinary comment'}
            for i, author in enumerate(('lane', 'lane/build/test', 'lane-build', 'lanes'))]}]
        self.assertEqual(['2', '3'], [p['comment'] for p in waiting.comment_pointers(rows, 'lane')])
        self.assertEqual(['1', '2', '3'], [p['comment'] for p in waiting.comment_pointers(rows, 'lane/review')])

    def test_catalog_record_on_task_does_not_enter_pointer_fingerprint(self):
        ordinary = {'id': '1', 'author': 'another', 'text': 'A plain task comment'}
        record = {'id': '2', 'author': 'another', 'text': 'Kind: reference-v1\n{}'}
        before = waiting.comment_pointers([{'id': 't', 'comments': [ordinary]}], 'caller')
        after = waiting.comment_pointers([{'id': 't', 'comments': [ordinary, record]}], 'caller')
        self.assertEqual(['1'], [pointer['comment'] for pointer in after])
        self.assertEqual(1, after.total)
        self.assertEqual(waiting.coordinator_view([], {}, before)['fingerprint'],
                         waiting.coordinator_view([], {}, after)['fingerprint'])

    def test_the_newest_comment_wakes_even_when_it_ties_and_falls_out_of_the_bound(self):
        import random
        def rows(tasks):
            return [{'id': t, 'comments': [{'id': c, 'author': 'other', 'text': 'x', 'created_at': '2026-10-31T09:00:00Z'}
                                           for c in ids]} for t, ids in tasks.items()]
        def print_of(tasks):
            return waiting.coordinator_view([], {}, waiting.comment_pointers(rows(tasks), 'me'))['fingerprint']
        before = {'t1': [str(n) for n in range(1, 100)]}
        after = {'t1': [str(n) for n in range(1, 101)]}
        # Numeric ids: "100" sorts below "9" as a string and used to fall out of the 20.
        self.assertNotEqual(print_of(before), print_of(after))
        # Random ids, tied time, across tasks: any addition changes the fingerprint, in any order.
        generator = random.Random(457)
        base = {'a': ['%08x' % generator.getrandbits(32) for _ in range(40)], 'b': ['%08x' % generator.getrandbits(32) for _ in range(40)]}
        seen = {print_of(base)}
        for task in ('a', 'b', 'z'):
            grown = {name: list(ids) for name, ids in base.items()}
            grown.setdefault(task, []).append('%08x' % generator.getrandbits(32))
            seen.add(print_of(grown))
        self.assertEqual(4, len(seen))
        self.assertEqual(print_of(base), print_of({'b': base['b'], 'a': list(reversed(base['a']))}))
        # The same count with a different comment outside the bounded list is still a change.
        swapped = {name: list(ids) for name, ids in base.items()}
        swapped['a'][0] = 'ffffffff'
        self.assertNotEqual(print_of(base), print_of(swapped))
        shown = waiting.comment_pointers(rows(after), 'me')
        self.assertEqual(waiting.COMMENT_POINTER_LIMIT, len(shown))
        self.assertEqual(100, shown.total)

    def test_without_the_parameter_the_fingerprint_is_the_cli_fingerprint(self):
        task = self.new_task()
        plain = self.baseline(comments=False)
        self.assertNotIn('comments', plain)
        expected = self.backend.coordinator_wait(self.project, self.service.authenticate(self.agent), 15)
        self.assertEqual(expected['fingerprint'], plain['fingerprint'])
        self.comment(self.tokens['carl'], task)
        self.assertEqual(plain['fingerprint'], self.baseline(comments=False)['fingerprint'])
        self.assertNotEqual(plain['fingerprint'], self.baseline()['fingerprint'])

    def test_it_blocks_until_a_comment_arrives_and_a_writer_is_not_held_up(self):
        task = self.new_task()
        since = self.baseline()['fingerprint']
        query = '&comments=others&timeout=20&since=' + since
        entered, release, seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.wait(query=query))
        try:
            self.assertTrue(entered.wait(20), 'the wait never went to sleep between passes')
            self.assertTrue(thread.is_alive())
            # No lock is held while it sleeps: the service lock and a write both complete
            # while the waiter is still parked in ``_sleep_unless_gone``.
            self.assertTrue(self.service.store.lock.acquire(timeout=1))
            self.service.store.lock.release()
            self.comment(self.tokens['carl'], task, 'wake up')
        finally:
            release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        answer = box['answer']
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['changed'])
        self.assertEqual({'blocked': True, 'timed_out': False}, {key: answer.data['wait'][key]
                                                                  for key in ('blocked', 'timed_out')})
        self.assertEqual(1, len(seen), 'the wait did not wake on the first pass after the comment')

    def test_the_timeout_answers_unchanged_and_a_baseline_never_blocks(self):
        since = self.baseline()['fingerprint']
        real = self.backend.coordinator_wait

        def measured(*args, **kwargs):
            clock.advance(0.1)
            with clock.real_time():
                return real(*args, **kwargs)
        # kittrial-5bb.647: drive the 1 s timeout on ServerClock so a loaded first pass
        # (>= 0.5 s) cannot exit before 0.9 s, and verify the baseline never enters sleep.
        clock = ServerClock()
        clock.install(self)
        seen = self.clock_sleeps(clock)
        with mock.patch.object(self.backend, 'coordinator_wait', side_effect=measured):
            answer = self.wait(query='&comments=others&timeout=1&since=' + since)
            self.assertIs(False, answer.data['changed'])
            self.assertIs(True, answer.data['wait']['timed_out'])
            self.assertEqual(1.0, answer.data['wait']['seconds'])
            self.assertEqual([0.4, 0.3], [round(pause, 6) for pause in seen])
            self.assertEqual(since, answer.data['fingerprint'])
            sleeps_before_baseline = len(seen)
            baseline = self.wait(query='&comments=others&timeout=30')
        self.assertEqual(200, baseline.status, baseline.data)
        self.assertEqual(sleeps_before_baseline, len(seen), 'a baseline read must never sleep')
        self.assertNotIn('wait', baseline.data)

    def test_notes_wake_the_blocking_wait(self):
        since = self.baseline()['fingerprint']
        entered, release, seen = self.sleep_gate()
        with mock.patch.object(http_service.ApiHandler, '_notes_waking',
                               return_value=[]) as notes:
            thread, box = self.in_thread(lambda: self.wait(query='&comments=others&timeout=20&since=' + since))
            try:
                self.assertTrue(entered.wait(20), 'the wait never went to sleep between passes')
                note = {'id': 'note_1', 'to': {'project': self.project}, 'from': {'project': 'other'},
                        'created_at': '2026-01-01T00:00:00Z', 'reply_to': None, 'thread': 'note_1'}
                notes.return_value = [note]
            finally:
                release.set()
            thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(200, box['answer'].status, box['answer'].data)
        self.assertIs(True, box['answer'].data['changed'])
        self.assertEqual(['note_1'], [row['note'] for row in box['answer'].data['coordinator_notes']])
        self.assertEqual(1, len(seen), 'the wait did not wake on the first pass after the note')

    def test_bad_values_are_refused(self):
        since = '&since=' + waiting.fingerprint([])
        for query in ('&timeout=51', '&timeout=-1', '&timeout=x', '&timeout=', '&timeout=1.5', '&timeout=+5',
                      '&timeout=5&timeout=5', '&comments=all', '&comments=', '&comments=others&comments=others'):
            with self.subTest(query=query):
                refused = self.wait(query=query + since)
                self.assertEqual(400, refused.status, refused.data)

    def test_a_revoked_grant_ends_the_wait_with_a_refusal(self):
        since = self.baseline()['fingerprint']
        # kittrial-5bb.647: revoke while the loop is held on its first sleep, then release
        # the sleep immediately. Removing both the old 0.5 s timer and the real 4*cost
        # sleep prevents a slow first pass under load from delaying refusal past join/8 s.
        entered, release, seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.wait(query='&comments=others&timeout=30&since=' + since))
        try:
            self.assertTrue(entered.wait(20), 'the wait never went to sleep between passes')
            self.assertEqual(200, self.grant(method='DELETE').status)
        finally:
            release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(403, box['answer'].status)
        self.assertEqual(1, len(seen), 'the wait did not refuse on the first pass after revocation')

    def test_a_revoked_credential_ends_the_wait(self):
        since = self.baseline()['fingerprint']
        entered, release, seen = self.sleep_gate()
        thread, box = self.in_thread(lambda: self.wait(query='&comments=others&timeout=30&since=' + since))
        try:
            self.assertTrue(entered.wait(20), 'the wait never went to sleep between passes')
            self.assertEqual(200, self.request('POST', '/v1/agents/%s/disable' % self.agent_id, {},
                                               token=self.tokens['cora']).status)
        finally:
            release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertIn(box['answer'].status, (401, 403, 404))
        self.assertEqual(1, len(seen), 'the wait did not refuse on the first pass after disable')

    def test_caps_answer_at_once_with_todays_read(self):
        since = self.baseline()['fingerprint']
        second, second_id = self.agent_with_id('cora', 'Egret')
        self.assertEqual(200, self.grant(second_id).status)
        second_since = self.baseline(second)['fingerprint']
        slots = http_service.WaitSlots()
        holder_admitted = threading.Event()
        release_holder = threading.Event()
        hold_timed_out = threading.Event()
        take = slots.take
        competitor_sleeps = []
        real_sleep = http_service.ApiHandler._sleep_unless_gone

        def observe_take(key, total_cap, key_cap, *args, **kwargs):
            # kittrial-5bb.207 (D3): the slot key is the credential, and admission also
            # counts the source address; the holder is the only caller before this is set.
            admitted = take(key, total_cap, key_cap, *args, **kwargs)
            if admitted and not holder_admitted.is_set():
                # The slot is counted and its lock released. Keep the first
                # holder in admission until both real competitors have answered.
                holder_admitted.set()
                if not release_holder.wait(20):
                    hold_timed_out.set()
            return admitted

        def record_sleep(handler, seconds):
            if not release_holder.is_set():
                competitor_sleeps.append(seconds)
            return real_sleep(handler, seconds)

        with mock.patch.object(http_service.ApiHandler, '_wait_slots', slots), \
                mock.patch.object(http_service.ApiHandler, 'WAIT_GLOBAL_CAP', 1), \
                mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', record_sleep), \
                mock.patch.object(slots, 'take', side_effect=observe_take):
            thread, box = self.in_thread(lambda: self.wait(query='&comments=others&timeout=3&since=' + since))
            try:
                self.assertTrue(holder_admitted.wait(20), 'the holder did not take the wait slot')
                # Same credential again, and another credential over the global cap.
                for token, mark in ((self.agent, since), (second, second_since)):
                    answer = self.wait(token, '&comments=others&timeout=30&since=' + mark)
                    self.assertEqual(200, answer.status, answer.data)
                    self.assertEqual({'blocked': False, 'reason': 'busy'}, answer.data['wait'])
                    self.assertIs(False, answer.data['changed'])
                self.assertEqual([], competitor_sleeps, 'a capped competitor entered sleep')
            finally:
                release_holder.set()
                thread.join(20)
            self.assertFalse(thread.is_alive(), 'the holder did not release the wait slot')
            self.assertFalse(hold_timed_out.is_set(), 'the holder ran out of time before the competitors answered')
            self.assertIs(True, box['answer'].data['wait']['timed_out'])
            # The same isolated slot table admits another wait and is empty afterwards.
            self.assertIs(True, self.wait(query='&comments=others&timeout=1&since=' + since).data['wait']['blocked'])
            self.assertEqual((0, {}), (slots._total, slots._by_key))

    def test_a_client_that_hangs_up_ends_the_loop_and_frees_its_slot(self):
        since = self.baseline()['fingerprint']
        calls = []
        real = self.backend.coordinator_wait

        def counting(*args, **kwargs):
            calls.append(time.monotonic())
            return real(*args, **kwargs)
        # kittrial-5bb.647: wait for the loop's own sleep-entry event, hang up, wait for
        # ``_sleep_unless_gone`` returning False (the product's "noticed" event), then
        # wait for slot release and verify no pass started after the hang-up was noticed.
        entered = threading.Event()
        gone = threading.Event()
        real_sleep = http_service.ApiHandler._sleep_unless_gone
        at_notice = {}

        def observed(handler, seconds):
            entered.set()
            slept = real_sleep(handler, seconds)
            if not slept and not gone.is_set():
                at_notice['passes'] = len(calls)
                gone.set()
            return slept
        with mock.patch.object(self.backend, 'coordinator_wait', side_effect=counting), \
                mock.patch.object(http_service.ApiHandler, '_sleep_unless_gone', observed):
            connection = socket.create_connection(('127.0.0.1', self.port))
            connection.sendall(('GET %s&timeout=50&since=%s HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n\r\n'
                                % (WAIT + '&comments=others', since, self.agent)).encode())
            self.assertTrue(entered.wait(20), 'the wait never went to sleep between passes')
            connection.close()
            self.assertTrue(gone.wait(20), 'the loop never noticed the hang-up')
            self.assertTrue(wait_until(lambda: self.slot_free(self.agent_id), 20),
                            'the hung-up wait did not release its slot')
            self.assertGreaterEqual(at_notice['passes'], 1, 'the wait never read the backend before the hang-up')
            self.assertEqual(at_notice['passes'], len(calls), 'a pass began after the hang-up was noticed')
        # Its slot was released: the same credential can wait again.
        self.assertIs(True, self.wait(query='&comments=others&timeout=1&since=' + since).data['wait']['blocked'])

    def slot_free(self, key):
        slots = http_service.ApiHandler._wait_slots
        with slots._lock:
            return key not in slots._by_key

    def test_the_timeout_bounds_the_whole_request_even_when_each_read_is_slow(self):
        since = self.baseline()['fingerprint']
        real = self.backend.coordinator_wait
        calls = []

        def slow(*args, **kwargs):
            calls.append(time.monotonic())
            clock.advance(0.3)
            try:
                with clock.real_time():
                    return real(*args, **kwargs)
            finally:
                spent.append(time.monotonic() - calls[-1])
        spent = []
        # kittrial-5bb.647: the server thread's clock is virtual, so the loop's
        # schedule (which passes start, where the bound falls) is a computation,
        # not a race against a loaded scheduler. The old test slept for real on
        # both sides and allowed 0.15 s of slack for the host - slack a capped
        # core eats. Everything the loop measures is now charged to ServerClock.
        clock = ServerClock()
        clock.install(self)
        seen = self.clock_sleeps(clock)
        with mock.patch.object(self.backend, 'coordinator_wait', side_effect=slow):
            answer = self.wait(query='&comments=others&timeout=2&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['wait']['timed_out'])
        # The first read counts: from the route's start the request ends inside its two seconds, not after them.
        # At most the timeout plus the one read that was running at the bound (measured on the loop's own clock).
        self.assertLessEqual(answer.data['wait']['seconds'], 2.0 + max(spent) + 0.15)
        # The interval grows with the cost of a read (four times it), so a slow backend is read less often.
        self.assertLessEqual(len(calls), 3)
        # And with the clock virtual it is exactly the schedule bounded_pause prescribes
        # for a 0.3 s read: the FIRST read is already slow, so the first pause is four
        # times it: pass 1 ends at 0.3 (cost 0.3); pause min(max(0.2, 1.2), 2-0.3-0.3=1.4)
        # = 1.2 -> 1.5; pass 2 ends at 1.8; next pause min(1.2, 2-1.8-0.3) < 0, so
        # nothing more starts. One pause, two passes, 1.8 reported: inside the two
        # seconds, with the grown interval doing exactly what it is documented to do.
        self.assertEqual(2, len(calls), 'passes started: %r; pauses: %r' % (calls, seen))
        self.assertEqual([1.2], [round(pause, 6) for pause in seen], 'pauses: %r' % (seen,))
        self.assertEqual(1.8, answer.data['wait']['seconds'])

    def test_a_read_slower_than_every_earlier_one_can_overrun_and_the_wait_reports_it_truthfully(self):
        since = self.baseline()['fingerprint']
        real = self.backend.coordinator_wait
        calls = []

        def varied(*args, **kwargs):
            calls.append(time.monotonic())
            clock.advance(0.05 if len(calls) == 1 else 2.5)   # the second read is far slower than the first
            with clock.real_time():
                return real(*args, **kwargs)
        # kittrial-5bb.647: virtual clock as above. The 2.5 s read is charged to it at
        # once, so wait.seconds is the schedule's own number and the old 0.5 s of
        # wall-clock slack for a loaded host is gone: the schedule is 0.05 (first read)
        # + 0.2 (the first pause: max(WAIT_INTERVAL, four times the 0.05 read), both 0.2)
        # + 2.5 (the slow read) = 2.75, which the route reports rounded to 2.8.
        clock = ServerClock()
        clock.install(self)
        seen = self.clock_sleeps(clock)
        with mock.patch.object(self.backend, 'coordinator_wait', side_effect=varied):
            answer = self.wait(query='&comments=others&timeout=2&since=' + since)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIs(True, answer.data['wait']['timed_out'])
        # The documented soft bound: the slow read overran the 2 seconds, nothing started another
        # pass after it, and wait.seconds tells the caller how long the request really held.
        self.assertEqual(2, len(calls), 'passes started: %r; pauses: %r' % (calls, seen))
        self.assertEqual([0.2], [round(pause, 6) for pause in seen], 'the loop paused when it should not have')
        self.assertGreater(answer.data['wait']['seconds'], 2.0)
        self.assertEqual(2.8, answer.data['wait']['seconds'])

    def test_the_public_text_does_not_promise_a_hard_bound(self):
        root = Path(__file__).resolve().parent.parent
        docs = (root / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8')
        page = (root / 'web' / 'js' / 'agentSetup.js').read_text(encoding='utf-8')
        self.assertIn('The bound is soft', docs)
        self.assertIn('no new pass starts after the bound', docs)
        self.assertIn('not from authentication or admission', ' '.join(docs.split()))
        self.assertNotIn('holds for up to 50 seconds', page)
        self.assertIn('a loaded server can take longer', page)

    def test_comments_of_a_project_the_caller_does_not_coordinate_never_appear(self):
        beta = self.create_project(self.admin, 'Beta')
        self.assertEqual(200, self.member('cora', 'coordinator', project=beta, token=self.admin).status)
        secret, agent_id = self.agent_with_id('cora', 'Two', projects=[self.project, beta])
        self.assertEqual(200, self.grant(agent_id).status)
        before = self.baseline(secret)
        task = self.request('POST', '/v1/projects/%s/tasks' % beta, {'title': 'secret beta'},
                            token=self.admin).data['id']
        made = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (beta, task), {'text': 'hidden'},
                            token=self.admin)
        self.assertEqual(201, made.status, made.data)
        after = self.baseline(secret)
        self.assertEqual(before['fingerprint'], after['fingerprint'])
        self.assertNotIn(beta, json.dumps(after))
        self.assertNotIn(task, json.dumps(after))


@unittest.skipUnless(shutil.which('openssl'), 'openssl is not installed; the test certificate is made with it')
class TlsHangupTests(unittest.TestCase):
    """The sleep must notice a TLS client that has gone: its close_notify is encrypted and sits in
    front of the EOF, so peeking the raw socket never sees the end."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cert, key = str(Path(tmp.name) / 'c.crt'), str(Path(tmp.name) / 'c.key')
        subprocess.check_call([shutil.which('openssl'), 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                               '-keyout', key, '-out', cert, '-subj', '/CN=localhost',
                               '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, key)
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        client = ssl.create_default_context(cafile=cert).wrap_socket(
            socket.create_connection(listener.getsockname()), server_hostname='localhost', do_handshake_on_connect=False)
        accepted = server.wrap_socket(listener.accept()[0], server_side=True, do_handshake_on_connect=False)
        shaker = threading.Thread(target=accepted.do_handshake)
        shaker.start()
        client.do_handshake()
        shaker.join(10)
        self.addCleanup(accepted.close)
        self.addCleanup(client.close)
        self.client = client
        self.handler = http_service.ApiHandler.__new__(http_service.ApiHandler)
        self.handler.connection = accepted
        self.handler.close_connection = False

    def test_a_silent_client_is_not_gone(self):
        started = time.monotonic()
        self.assertIs(True, self.handler._sleep_unless_gone(0.4))
        self.assertGreaterEqual(time.monotonic() - started, 0.35)

    def test_a_client_that_closes_cleanly_and_disconnects_ends_the_sleep_at_once(self):
        self.client.setblocking(False)
        try:
            self.client.unwrap()                        # sends close_notify
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            pass
        self.client.close()
        started = time.monotonic()
        self.assertIs(False, self.handler._sleep_unless_gone(5.0))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_client_that_just_drops_the_connection_ends_the_sleep_at_once(self):
        self.client.close()
        started = time.monotonic()
        self.assertIs(False, self.handler._sleep_unless_gone(5.0))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_bytes_sent_during_the_wait_do_not_end_it_but_close_the_connection_after_the_answer(self):
        self.client.sendall(b'G')
        started = time.monotonic()
        self.assertIs(True, self.handler._sleep_unless_gone(0.4))
        self.assertGreaterEqual(time.monotonic() - started, 0.35)
        self.assertIs(True, self.handler.close_connection)


class EndpointReadTests(unittest.TestCase):
    """The canonical endpoint read (work.execute) the HTTP route and a host form share."""

    ME = 'agent_me'

    def row(self, ident, comments, status='open'):
        return {'id': ident, 'title': 'Task ' + ident, 'issue_type': 'task', 'status': status,
                'assignee': None, 'description': 'Intent', 'acceptance_criteria': 'Acceptance',
                'labels': [], 'priority': 2, 'created_by': 'x', 'created_at': '2026-09-01T00:00:00Z',
                'updated_at': '2026-09-15T09:00:00Z', 'dependencies': [], 'comments': comments}

    def comment(self, ident, author, minute, text='hello'):
        return {'id': ident, 'issue_id': 't', 'author': author, 'text': text,
                'created_at': '2026-09-15T10:%02d:00Z' % minute}

    def read(self, rows, *flags):
        import shutil
        import tempfile
        import work
        root = Path(tempfile.mkdtemp(prefix='blocking-wait-'))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        project = root / 'projects' / 'p'
        project.mkdir(parents=True)
        lines = '\n'.join(json.dumps(row) for row in rows)
        return work.execute(project, self.ME, 'wait', ['--coordinator', '--idle-minutes', '15'] + list(flags),
                            {}, lambda _argv: lines, operators=[self.ME])

    def test_the_flag_adds_pointers_without_text_and_folds_them_in_only_when_asked(self):
        rows = [self.row('t1', [self.comment('1', 'carl', 1, 'secret words'),
                                self.comment('2', self.ME, 2), self.comment('3', self.ME + '/lane', 3)]),
                self.row('t2', [self.comment('1', 'drew', 4)], status='closed')]
        plain = self.read(rows)
        asked = self.read(rows, '--comments-others')
        self.assertNotIn('comments', plain)
        self.assertEqual([('t1', '1', 'carl'), ('t2', '1', 'drew')],
                         [(r['task'], r['comment'], r['author']) for r in asked['comments']])
        self.assertNotIn('secret words', json.dumps(asked))
        self.assertNotEqual(plain['fingerprint'], asked['fingerprint'])
        quiet = self.read([self.row('t1', [self.comment('2', self.ME, 2)])], '--comments-others')
        self.assertEqual([], quiet['comments'])
        # The fingerprint of a read without the flag does not move when comments arrive.
        self.assertEqual(plain['fingerprint'], self.read(rows[:1] + [self.row('t2', [])])['fingerprint'])

    def test_the_flag_belongs_to_the_coordinator_form(self):
        with self.assertRaises(ValueError):
            waiting.parse_read_args(['--comments-others'])


if __name__ == '__main__':
    unittest.main()
