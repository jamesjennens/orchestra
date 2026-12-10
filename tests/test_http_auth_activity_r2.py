"""kittrial-5bb.592 r2: the review items of r1 (REQUEST CHANGES 01a2197c and the 20:43Z and 21:06Z addenda).

One class per item:
- Reconcile: unsaved-wedge, and VERIFIED condition 1 (reconcile carries over an explicit allow-list only);
- BackwardClock: backward-clock-lengthens;
- SlowPath: windows-read-lock, and condition 2 (a real concurrent reader and writer on Windows);
- Pins: fence-and-flush-pins;
- ExpiryOutsideLock: expiry-inside-lock;
- AnonymousRefresh: anonymous-paths-refresh;
- Ctime and Csrf: Opus NOTE 1 and Neon N2.
"""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import admin
import http_auth
import http_authority
from test_http_session_limits import LimitedHarness
import test_invites


def disk(store):
    return json.loads(store.path.read_text(encoding='utf-8'))


def hold_state_lock(store):
    """Hold <state>.lock exclusively from another thread until the returned release() is called."""
    entered, release = threading.Event(), threading.Event()

    def hold():
        with http_authority.file_lock(str(store.path) + '.lock'):
            entered.set()
            release.wait(30)
    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert entered.wait(5)

    def done():
        release.set()
        thread.join(5)
    return done


def restore_new(case, root, store, now):
    """The real restore-new publisher, run against the fixture's own state (process discovery suppressed)."""
    backups = root / 'backups'
    backups.mkdir(exist_ok=True)
    (backups / admin.HTTP_STATE_JSON).write_bytes(store.path.read_bytes())
    with mock.patch.object(admin, 'http_service_processes', return_value=[]):
        return admin.restore_http_state(root, named=str(store.path), credentials='revoke', now=now)


CHILD_AUTH = """
import json, sys
from http_auth import HttpError, Store, Service
data = json.load(sys.stdin)
service = Service(Store(data['path'], clock=lambda: data['now']))
out = []
for token in data['tokens']:
    try:
        service.authenticate(token)
        out.append(200)
    except HttpError as error:
        out.append(error.status)
print(json.dumps(out))
"""


class Reconcile(LimitedHarness):
    """unsaved-wedge: an unsaved change and another writer's newer image are reconciled, never a 503 for good."""

    def setUp(self):
        super().setUp()
        self.token = self.login_with_session().data['session']['token']

    def other_writer(self, **changes):
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        other.state.update(changes)
        other.save()
        return other

    def in_another_process(self, *tokens):
        done = subprocess.run([sys.executable, '-c', CHILD_AUTH], cwd=KIT, text=True, capture_output=True,
                              timeout=60, input=json.dumps({'path': str(self.store.path), 'now': self.tick[0],
                                                            'tokens': list(tokens)}))
        self.assertEqual(0, done.returncode, done.stderr)
        return json.loads(done.stdout)

    def test_unauthenticated_401_after_another_writer_does_not_wedge(self):
        # Neon's exact sequence: A commits a new generation, then ONE request without a token to B.
        self.other_writer(activity_fixture_nonce=1)
        self.assertEqual(401, self.request('GET', '/v1/projects').status)
        # The refusal chose the current image before its audit entry, so that entry is saved at once.
        self.assertIsNone(self.store.unsaved_since)
        self.assertEqual(200, self.session(self.token).status)
        self.assertEqual(201, self.login_with_session().status)
        self.assertIsNone(self.store.unsaved_since)
        on_disk = disk(self.store)
        self.assertEqual(1, on_disk['activity_fixture_nonce'])
        self.assertTrue(any(event['action'] == 'authorization' and event['outcome'] == 'denied'
                            for event in on_disk['audit']))

    def test_held_lock_refusal_audit_then_other_write_recovers(self):
        # Opus p7, in process: the refusal's audit entry is kept in memory while the lock is held.
        release = hold_state_lock(self.store)
        try:
            with mock.patch.object(self.store, 'SOON_WAIT', 0.2):
                self.assertEqual(401, self.request('GET', '/v1/projects', token='made-up').status)
        finally:
            release()
        self.assertIsNotNone(self.store.unsaved_since)
        self.other_writer(activity_fixture_nonce=2)
        self.assertEqual(200, self.session(self.token).status)
        self.assertIsNone(self.store.unsaved_since)
        self.assertEqual(2, disk(self.store)['activity_fixture_nonce'])

    def test_unsaved_narrowing_is_replayed_onto_the_newer_image(self):
        session = self.login_with_session().data['session']['token']
        digest = http_auth.token_hash(session)
        with mock.patch.object(http_auth, 'file_lock', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.service.revoke_session(digest)
        self.assertIsNotNone(self.store.unsaved_since)
        self.other_writer(activity_fixture_nonce=3)
        self.assertEqual(401, self.session(session).status)
        self.assertEqual(200, self.session(self.token).status)
        on_disk = disk(self.store)
        self.assertTrue(on_disk['sessions'][digest]['revoked'])
        self.assertEqual(3, on_disk['activity_fixture_nonce'])
        self.assertEqual([401, 200], self.in_another_process(session, self.token))

    def test_both_sides_changed_keeps_the_narrower_and_audits_it(self):
        project = self.create_project(self.token, 'Reconcile')
        member = self.request('POST', '/v1/accounts', {'username': 'mira'}, token=self.token).data['id']
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (project, member),
                                           {'role': 'coordinator'}, token=self.token).status)
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        # Mine, unsaved: a demotion to contributor (a narrowing) and a new name (not on the list).
        self.store.state['memberships'][project][member] = 'contributor'
        self.store.state['projects'][project]['name'] = 'Mine'
        self.store.unsaved_since = self.tick[0]
        # Theirs: the same membership lowered further, and the name changed too.
        other.state['memberships'][project][member] = 'viewer'
        other.state['projects'][project]['name'] = 'Theirs'
        other.save()
        self.assertEqual(200, self.session(self.token).status)
        on_disk = disk(self.store)
        self.assertEqual('viewer', on_disk['memberships'][project][member])
        self.assertEqual('Theirs', on_disk['projects'][project]['name'])
        events = [event for event in on_disk['audit'] if event['action'] == 'state.reconcile']
        self.assertEqual(1, len(events))
        self.assertIn('projects/%s/name' % project, events[0]['reason'])

    def membership(self, role):
        project = self.create_project(self.token, 'Roles')
        member = self.request('POST', '/v1/accounts', {'username': 'rolf'}, token=self.token).data['id']
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' % (project, member),
                                           {'role': role}, token=self.token).status)
        return project, member

    def test_a_lowered_role_never_revives_a_removed_membership(self):
        project, member = self.membership('coordinator')
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        self.store.state['memberships'][project][member] = 'viewer'
        self.store.unsaved_since = self.tick[0]
        del other.state['memberships'][project][member]
        other.save()
        self.assertEqual(200, self.session(self.token).status)
        self.assertNotIn(member, disk(self.store)['memberships'][project])

    def test_an_unsaved_stamp_never_moves_a_deadline_past_theirs(self):
        session = self.login_with_session().data['session']['token']
        digest = http_auth.token_hash(session)
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        theirs = other.state['sessions'][digest]['idle_expires']
        self.store.state['sessions'][digest]['idle_expires'] = theirs + 500
        self.store.state['sessions'][digest]['last_used_raw'] += 500
        self.store.unsaved_since = self.tick[0]
        other.state['activity_fixture_nonce'] = 5
        other.save()
        self.assertEqual(200, self.session(self.token).status)
        saved = disk(self.store)['sessions'][digest]
        self.assertEqual(theirs, saved['idle_expires'])
        self.assertEqual(other.state['sessions'][digest]['last_used_raw'], saved['last_used_raw'])

    def test_removing_a_flag_or_a_deadline_is_not_carried(self):
        session = self.login_with_session().data['session']['token']
        digest = http_auth.token_hash(session)
        self.service.revoke_session(digest)
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        del self.store.state['sessions'][digest]['revoked']
        del self.store.state['sessions'][digest]['absolute_expires']
        self.store.unsaved_since = self.tick[0]
        other.state['activity_fixture_nonce'] = 6
        other.save()
        self.assertEqual(200, self.session(self.token).status)
        saved = disk(self.store)['sessions'][digest]
        self.assertTrue(saved['revoked'])
        self.assertIn('absolute_expires', saved)
        self.assertEqual(401, self.session(session).status)

    def test_restore_new_drops_an_unsaved_session_and_credential(self):
        # Condition 1: an unsaved widening (here put in memory directly, as no route keeps one) is never
        # carried over a restore-new that revoked every session: it is dropped, in both processes.
        project = self.create_project(self.token, 'Restored')
        worker = self.request('POST', '/v1/projects/%s/worker-credentials' % project,
                              {'label': 'w', 'actor': 'worker'}, token=self.token).data['credential']
        state = self.store.state
        new_session = 'unsaved-session-' + 'a' * 40
        state['sessions'][http_auth.token_hash(new_session)] = dict(
            state['sessions'][http_auth.token_hash(self.token)], revoked=False)
        new_secret = 'unsaved-credential-' + 'b' * 40
        new_id = 'cred_unsaved0001'
        state['credentials'][new_id] = dict(state['credentials'][worker['id']], id=new_id,
                                            token_hash=http_auth.token_hash(new_secret), revoked=False)
        state['credential_tokens'][http_auth.token_hash(new_secret)] = new_id
        self.store.unsaved_since = self.tick[0]
        message = restore_new(self, self.tmp_path, self.store, self.tick[0])
        self.assertIn('Every session in it was revoked', message)
        self.assertEqual(401, self.session(new_session).status)
        self.assertEqual(401, self.request('GET', '/v1/projects/%s/tasks' % project, token=new_secret).status)
        self.assertEqual(401, self.session(self.token).status)
        on_disk = disk(self.store)
        self.assertNotIn(http_auth.token_hash(new_session), on_disk['sessions'])
        self.assertNotIn(new_id, on_disk['credentials'])
        self.assertEqual([401, 401], self.in_another_process(new_session, new_secret))
        events = [event for event in on_disk['audit'] if event['action'] == 'state.reconcile']
        self.assertEqual(1, len(events))
        self.assertIn('dropped', events[0]['reason'])

    def test_a_stamp_never_revives_a_session_theirs_revoked(self):
        session = self.login_with_session().data['session']['token']
        digest = http_auth.token_hash(session)
        before = disk(self.store)['sessions'][digest]
        self.tick[0] += 30
        self.assertEqual(200, self.session(session).status)             # a pending, not yet due, stamp
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        other.state['sessions'][digest]['revoked'] = True
        other.save()
        self.store.unsaved_since = self.tick[0]
        self.service.stop_activity()
        after = disk(self.store)['sessions'][digest]
        self.assertTrue(after['revoked'])
        self.assertEqual(before['last_used'], after['last_used'])
        self.assertEqual(before['idle_expires'], after['idle_expires'])
        # kittrial-5bb.592 r3 (Neon N-1): reconciled and written, not passed by a swallowed 503.
        self.assertIsNone(self.store.unsaved_since)


class BackwardClock(LimitedHarness):
    """backward-clock-lengthens: a wall clock stepped back makes the stamp due, so idle counts from the real use."""

    def test_backward_step_then_idle_refuses_at_base_deadline(self):
        for explicit_save in (False, True):
            with self.subTest(explicit_save=explicit_save):
                self.tick[0] += 2000
                token = self.login_with_session().data['session']['token']
                start = self.tick[0]
                self.tick[0] = start + 10
                self.assertEqual(200, self.session(token).status)
                self.tick[0] = start - 990                                     # the wall clock steps back 1000 s
                self.assertEqual(200, self.session(token).status)
                if explicit_save:
                    self.store.save()
                idle = self.service.session_idle
                # r1 kept the pre-step last_used_raw, so idle counted from a time in the clock's future and
                # this session lived for the size of the step. Each probe is a use, so idle runs from it.
                self.tick[0] = start - 990 + idle - 1
                self.assertEqual(200, self.session(token).status)
                self.tick[0] = start - 990 + idle - 1 + idle
                self.assertEqual(401, self.session(token).status)

    def test_an_older_stamp_never_raises_last_used_raw(self):
        token = self.login_with_session().data['session']['token']
        digest = http_auth.token_hash(token)
        start = self.tick[0]
        self.tick[0] = start - 500
        self.assertEqual(200, self.session(token).status)
        self.assertEqual(start - 500, disk(self.store)['sessions'][digest]['last_used_raw'])
        self.service.stop_activity()
        self.assertEqual(start - 500, disk(self.store)['sessions'][digest]['last_used_raw'])


class SlowPath(LimitedHarness):
    """windows-read-lock: where the fast path is off, a read does not wait on <state>.lock."""

    def setUp(self):
        with mock.patch.object(sys, 'platform', 'win32'):
            super().setUp()
        self.assertFalse(self.store._stat_fast_path)
        self.token = self.login_with_session().data['session']['token']

    def test_slow_path_read_does_not_wait_on_a_held_lock(self):
        release = hold_state_lock(self.store)
        try:
            started = time.monotonic()
            self.assertEqual(200, self.session(self.token).status)
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            release()

    def test_a_changed_image_is_read_while_another_holds_the_lock(self):
        session = self.login_with_session().data['session']['token']
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        other.state['sessions'][http_auth.token_hash(session)]['revoked'] = True
        other.save()
        release = hold_state_lock(self.store)
        try:
            self.assertEqual(401, self.session(session).status)
            self.assertEqual(200, self.session(self.token).status)
        finally:
            release()

    @unittest.skipUnless(os.name == 'nt', 'a sharing violation on os.replace happens on Windows only')
    def test_a_real_concurrent_reader_never_loses_a_write_on_windows(self):
        stop = threading.Event()
        errors = []

        def reader():
            while not stop.is_set():
                try:
                    self.store._read_image()
                except (OSError, ValueError):
                    pass
                except Exception as error:          # anything else is a defect
                    errors.append(error)
        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            for nonce in range(40):
                with self.store.lock:
                    self.store.state['activity_fixture_nonce'] = nonce
                    self.store.save()
        finally:
            stop.set()
            thread.join(5)
        self.assertEqual([], errors)
        self.assertEqual(39, disk(self.store)['activity_fixture_nonce'])


class Pins(LimitedHarness):
    """fence-and-flush-pins: one test per surviving reviewer mutant."""

    def setUp(self):
        super().setUp()
        self.token = self.login_with_session().data['session']['token']

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the pinned-inode fast path is Linux only')
    def test_atomic_replace_keeping_size_and_mtime_is_seen(self):
        # Opus M1 / Neon M1: st_ino dropped from the identity.
        session = self.login_with_session().data['session']['token']
        self.assertEqual(200, self.session(session).status)
        path = self.store.path
        info = path.stat()
        text = path.read_text(encoding='utf-8')
        digest = http_auth.token_hash(session)
        data = json.loads(text)
        data['sessions'][digest]['revoked'] = True
        changed = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
        changed = changed + ' ' * (len(text.encode()) - len(changed.encode()))
        self.assertEqual(len(text.encode()), len(changed.encode()))
        temporary = path.with_name(path.name + '.same.tmp')
        temporary.write_text(changed, encoding='utf-8')
        os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(temporary, path)
        self.assertEqual((info.st_size, info.st_mtime_ns), (path.stat().st_size, path.stat().st_mtime_ns))
        self.assertEqual(401, self.session(session).status)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the pinned-inode fast path is Linux only')
    def test_pin_holds_an_open_fd_on_the_current_inode(self):
        # Neon M2: the pinned fd closed or dropped.
        for _ in range(2):
            pin = self.store._state_pin
            self.assertIsNotNone(pin)
            self.assertTrue(pin.alive)
            handle = pin.peek()[2][0]
            self.assertFalse(handle.closed)
            self.assertEqual(os.fstat(handle.fileno()).st_ino, self.store.path.stat().st_ino)
            self.store.save()

    def test_clock_past_idle_inside_write_aborts_the_flush(self):
        # Neon M8: the pre-replace activity.check() in Store._write disabled.
        digest = http_auth.token_hash(self.token)
        before = disk(self.store)['sessions'][digest]
        write = self.store._write
        records = self.store.records

        def late_write():
            if self.store._activity_write is not None:
                records.monotonic_now(now=before['absolute_expires'] + 1)
            return write()
        self.tick[0] += 61
        with mock.patch.object(self.store, '_write', late_write):
            self.session(self.token)
        self.assertEqual(before['last_used'], disk(self.store)['sessions'][digest]['last_used'])

    def test_stop_with_expired_pending_stamp_writes_nothing(self):
        # Opus M7: the stop flush skips the expiry test.
        digest = http_auth.token_hash(self.token)
        self.tick[0] += 30
        self.assertEqual(200, self.session(self.token).status)
        self.assertIn(('session', digest), self.service._pending_activity)
        self.store.records.monotonic_now(now=disk(self.store)['sessions'][digest]['idle_expires'] + 1)
        with mock.patch.object(self.store, '_write', wraps=self.store._write) as writes:
            self.service.stop_activity()
        self.assertEqual(0, writes.call_count)

    def test_persisted_idle_expires_is_observed_moment_plus_idle(self):
        # Opus B3 without a signal: the flush time never lengthens the session.
        digest = http_auth.token_hash(self.token)
        release = hold_state_lock(self.store)
        try:
            self.tick[0] += 61
            self.assertEqual(200, self.session(self.token).status)
            observed = self.service._pending_activity[('session', digest)].moment
        finally:
            release()
        self.tick[0] += 100
        self.store.records.monotonic_now(now=self.tick[0])
        self.service.stop_activity()
        saved = disk(self.store)['sessions'][digest]
        self.assertEqual(observed, saved['last_used'])
        self.assertEqual(min(saved['absolute_expires'], observed + self.service.session_idle), saved['idle_expires'])


class ExpiryOutsideLock(LimitedHarness):
    """expiry-inside-lock: the expiry clock (a SQLite commit) is read before store.lock is taken."""

    def test_expiry_clock_is_read_outside_the_store_lock(self):
        token = self.login_with_session().data['session']['token']
        held = []
        real = self.service._expiry_now

        def watch():
            held.append(self.store.lock._is_owned())
            return real()
        with mock.patch.object(self.service, '_expiry_now', watch):
            self.assertEqual(200, self.session(token).status)
        self.assertTrue(held)
        self.assertFalse(held[0])
        # Condition 3: a reload keeps the same RecordStore (Store.__init__ makes it once; _load never touches it).
        records = self.store.records
        other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        other.state['activity_fixture_nonce'] = 4
        other.save()
        self.assertEqual(200, self.session(token).status)
        self.assertIs(records, self.store.records)


class AnonymousRefresh(test_invites.InviteCase):
    """anonymous-paths-refresh: the reset and invite paths read the current image, after a restore-new too."""

    def restore(self):
        return restore_new(self, self.tmp, self.store, self.clock())

    def test_reset_redeem_after_restore_new_refuses_and_does_not_wedge(self):
        status, body = self.call('POST', '/v1/accounts', {'username': 'rita'}, self.admin)
        self.assertEqual(201, status, body)
        uid = body['id']
        status, issued = self.call('POST', '/v1/accounts/%s/reset' % uid, {}, self.admin, key='reset-key-592-r2')
        self.assertEqual(201, status, issued)
        admin_token = self.admin
        self.restore()
        status, body = self.call('POST', '/v1/accounts/%s/reset/redeem' % uid,
                                 {'reset_value': issued['reset_value'], 'new_password': 'rita-password-1'})
        self.assertIn(status, (400, 401, 404, 409, 422), body)
        self.assertIsNone(self.store.unsaved_since)
        fresh = self.session(test_invites.ADMIN, test_invites.ADMIN_PASSWORD)
        self.assertEqual(200, self.call('GET', '/v1/sessions/current', token=fresh)[0])
        self.assertEqual(401, self.call('GET', '/v1/sessions/current', token=admin_token)[0])

    def test_invite_lookup_after_restore_new_shows_revoked(self):
        made = self.invite()
        self.assertEqual(200, self.view(made['token'])[0])
        self.restore()
        status, body = self.view(made['token'])
        self.assertEqual(404, status, body)
        self.assertEqual(self.UNUSABLE, self.generic(status, body))

    def test_invite_redeem_after_restore_new_refuses(self):
        made = self.invite()
        self.restore()
        self.assertEqual(self.UNUSABLE, self.generic(*self.redeem(made['token'])))
        self.assertIsNone(self.store.unsaved_since)
        self.assertNotIn('nina', self.service.state['usernames'])


class Ctime(LimitedHarness):
    """Opus NOTE 1 / Neon N1: an in-place overwrite that puts the mtime back is still seen."""

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the pinned-inode fast path is Linux only')
    def test_in_place_overwrite_restoring_mtime_is_seen(self):
        token = self.login_with_session().data['session']['token']
        session = self.login_with_session().data['session']['token']
        self.assertEqual(200, self.session(session).status)
        path = self.store.path
        info = path.stat()
        text = path.read_text(encoding='utf-8')
        digest = http_auth.token_hash(session)
        data = json.loads(text)
        data['sessions'][digest]['revoked'] = True
        changed = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
        changed = changed + ' ' * (len(text.encode()) - len(changed.encode()))
        # The kernel stamps ctime from a coarse clock (one tick is a few ms), so an in-place write in the same tick
        # as the last save keeps its ctime: wait a tick, as any later edit by hand would.
        time.sleep(0.05)
        with open(path, 'r+', encoding='utf-8') as handle:            # the same inode, the same size
            handle.write(changed)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual((info.st_ino, info.st_size, info.st_mtime_ns),
                         (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns))
        self.assertEqual(401, self.session(session).status)
        self.assertEqual(200, self.session(token).status)


class Csrf(LimitedHarness):
    """Neon N2: a cookie POST refused for its CSRF token never extends the session."""

    def test_csrf_refused_post_does_not_extend_idle(self):
        import http.client
        token = self.login_with_session().data['session']['token']
        digest = http_auth.token_hash(token)
        before = disk(self.store)['sessions'][digest]
        self.tick[0] += 61
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            connection.request('POST', '/v1/accounts', json.dumps({'username': 'csrf-x'}),
                               {'Cookie': 'orchestra_session=' + token, 'Content-Type': 'application/json'})
            response = connection.getresponse()
            response.read()
            self.assertEqual(403, response.status)
        finally:
            connection.close()
        after = disk(self.store)['sessions'][digest]
        self.assertEqual(before['idle_expires'], after['idle_expires'])
        self.assertEqual(before['last_used'], after['last_used'])


if __name__ == '__main__':
    unittest.main()
