"""kittrial-5bb.592 r3: the r2 review items (REQUEST CHANGES 01a22ff7) under the VERIFIED r3 plan and its 8 conditions.

One class per item:
- WindowsIdentity: windows-ci (C1). The 3.13 log shows the path's stat and the handle's fstat disagree in
  st_ctime_ns; each _identity field is diverged in turn between os.stat and os.fstat, and the slow path still reads.
- BackwardDeferred: backward-clock-deferred (Neon M-1, codexrev MUST 1; C4, C5).
- AuditMultiplicity: audit-multiplicity (codexrev MUST 2; C6).
- FirstPublication: first-publication (codexrev MUST 3).
- RemovalAllowList: reconcile-removal-allowlist (Neon S-1; C7).
- IdentityPins: pins (Neon S-2).
- ReadSuperseded: found by the field measurement (coordinator 17:27Z); not in the r2 reviews.
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import http_auth
import http_service
from test_http_auth_activity_r2 import disk, hold_state_lock
from test_http_session_limits import LimitedHarness

_REAL_STAT = os.stat
_FIELDS = ('dev', 'ino', 'mtime_ns', 'ctime_ns')


def shifted(info, field):
    """``info`` with one identity field moved by one, as another API might report the same file."""
    head = list(info[:10])
    extra = {name: getattr(info, name) for name in ('st_atime', 'st_mtime', 'st_ctime', 'st_atime_ns', 'st_mtime_ns',
                                                    'st_ctime_ns', 'st_blksize', 'st_blocks', 'st_rdev', 'st_flags')
             if hasattr(info, name)}
    if field == 'dev':
        head[2] += 1
    elif field == 'ino':
        head[1] += 1
    else:
        extra['st_' + field] += 1
    return os.stat_result(head, extra)


class WindowsIdentity(LimitedHarness):
    """C1: where the fast path is off, the read's two identities come from the same call."""

    def setUp(self):
        with mock.patch.object(sys, 'platform', 'win32'):
            super().setUp()
        self.assertFalse(self.store._stat_fast_path)
        self.token = self.login_with_session().data['session']['token']

    def test_a_path_stat_that_disagrees_with_fstat_in_any_field_does_not_wedge_the_slow_path(self):
        state = os.path.realpath(str(self.store.path))
        for field in _FIELDS:
            with self.subTest(field=field):
                real_path_stat = Path.stat

                def stat(path, *args, **kwargs):
                    info = real_path_stat(path, *args, **kwargs)
                    same = os.path.realpath(os.fspath(path)) == state
                    return shifted(info, field) if same else info
                other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
                other.state['activity_fixture_nonce'] = field
                other.save()                                    # a newer image: the reader must read it
                with mock.patch.object(Path, 'stat', stat):
                    self.assertEqual(200, self.session(self.token).status)
                    with self.store.lock:
                        self.store.state['activity_fixture_mine'] = field
                        self.store.save()                       # the slow path's generation proof holds
                self.assertEqual(field, disk(self.store)['activity_fixture_mine'])

    def test_the_fast_path_is_linux_only(self):
        # C2: the fast path compares a path stat with a handle fstat, which agree only where they read the same inode.
        for platform, fast in (('linux', True), ('win32', False), ('darwin', False)):
            with self.subTest(platform=platform), mock.patch.object(sys, 'platform', platform):
                self.assertIs(fast, http_auth.Store(self.store.path)._stat_fast_path)


class BackwardDeferred(LimitedHarness):
    """Neon M-1 and codexrev MUST 1: a backward step narrows at once and stays narrowed until it is on disk."""

    def second_reader(self):
        """Another process: a fresh Store and Service on the same file."""
        store = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        return type(self.service)(store, public_url='https://office.example.invalid')

    def refused_by(self, service, token):
        try:
            service.authenticate(token)
            return 200
        except http_auth.HttpError as error:
            return error.status

    def stepped(self):
        token = self.login_with_session().data['session']['token']
        start = self.tick[0]
        self.tick[0] = start + 10
        self.assertEqual(200, self.session(token).status)
        self.tick[0] = start - 990                            # the wall clock steps back 1000 s
        return token, start

    def test_a_contended_get_after_a_step_back_still_narrows(self):
        token, start = self.stepped()
        idle = self.service.session_idle
        release = hold_state_lock(self.store)                 # the GET's wait=0 flush misses the lock
        try:
            self.assertEqual(200, self.session(token).status)
        finally:
            release()
        self.tick[0] = start - 960                            # a later use inside the cadence: still due (C4)
        self.assertEqual(200, self.session(token).status)
        self.tick[0] = start - 960 + idle + 1
        self.assertEqual(401, self.session(token).status)
        self.assertEqual(401, self.refused_by(self.second_reader(), token))   # what is on disk refuses too

    def test_a_contended_get_after_a_step_back_refuses_at_the_idle_deadline(self):
        # Neon M-1, E2E_GET_50MS_LOCK: no further use; the session ends at the step's idle deadline, as on main.
        token, start = self.stepped()
        release = hold_state_lock(self.store)
        try:
            self.assertEqual(200, self.session(token).status)
        finally:
            release()
        self.tick[0] = start - 990 + self.service.session_idle + 1
        self.assertEqual(401, self.session(token).status)

    def test_a_404_post_after_a_step_back_still_narrows(self):
        token, start = self.stepped()
        idle = self.service.session_idle
        # Neon M-1, E2E_POST_404: a write route that authenticates (stamp deferred) and then answers 404. An unknown
        # path is refused before authentication, so it observes nothing.
        self.assertEqual(404, self.request('POST', '/v1/projects/no-such-project/tasks', {}, token=token).status)
        self.tick[0] = start - 990 + idle + 1
        self.assertEqual(401, self.refused_by(self.second_reader(), token))
        self.assertEqual(401, self.session(token).status)

    def test_another_stores_pre_step_observation_never_raises_the_corrected_stamp(self):
        # codexrev MUST 1: B observed the session before the step; A corrected the stored stamp after it. B's shutdown
        # flush never raises it, whether it runs at once (the clock still before B's stamp) or after the clock has
        # passed B's stamp again (C5), while the session is still live.
        idle = self.service.session_idle
        for step, flush_at in ((500, -480), (100, 20)):
            with self.subTest(step=step, flush_at=flush_at):
                self.tick[0] += idle * 10
                token = self.login_with_session().data['session']['token']
                digest = http_auth.token_hash(token)
                start = self.tick[0]
                other = self.second_reader()
                self.tick[0] = start + 10
                self.assertEqual(200, self.refused_by(other, token))  # B: a pending, not yet due, observation
                self.tick[0] = start - step + 10                      # the clock steps back
                self.assertEqual(200, self.session(token).status)     # A corrects the stored stamp
                corrected = disk(self.store)['sessions'][digest]['last_used_raw']
                self.assertEqual(start - step + 10, corrected)
                self.tick[0] = start + flush_at
                self.assertLess(self.tick[0] - corrected, idle)        # still live: the flush is not skipped
                other.stop_activity()                                  # B's forced flush at shutdown
                self.assertEqual(corrected, disk(self.store)['sessions'][digest]['last_used_raw'])

    def test_adopting_a_newer_image_keeps_a_narrowing_not_yet_on_disk(self):
        token, start = self.stepped()
        digest = http_auth.token_hash(token)
        release = hold_state_lock(self.store)
        try:
            self.assertEqual(200, self.session(token).status)
        finally:
            release()
        writer = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
        writer.state['activity_fixture_nonce'] = 1
        writer.save()                                         # another writer's image, without the narrowing
        self.store.refresh_authority(reload=True)
        self.assertEqual(start - 990, self.store.state['sessions'][digest]['last_used_raw'])


class AuditBase(unittest.TestCase):
    def event(self, action):
        return {'time': '2026-12-01T00:00:00Z', 'request_id': None, 'user_id': None, 'actor': None,
                'credential_id': None, 'project_id': None, 'action': action, 'outcome': 'committed', 'reason': None}

    def count(self, action):
        return sum(1 for event in json.loads(self.path.read_text())['audit'] if event['action'] == action)


class AuditMultiplicity(AuditBase):
    """codexrev MUST 2 and C6: identical audit events are counted, never merged by value."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json'
        self.now = [1_800_000_000.0]
        self.a = http_auth.Store(self.path, clock=lambda: self.now[0])
        self.a.save()

    def another_writer(self, action):
        b = http_auth.Store(self.path, clock=lambda: self.now[0])
        b.state['audit'].append(self.event(action))
        b.save()

    def reconcile(self):
        self.a.unsaved_since = self.now[0]
        self.a.refresh_authority(reload=True)

    def test_two_identical_events_separated_by_another_save_both_survive(self):
        self.a.state['audit'].append(self.event('test.same'))
        self.a.save()
        self.another_writer('test.other')
        self.a.state['audit'].append(self.event('test.same'))   # value-equal to the durable one
        self.reconcile()
        self.assertEqual(2, self.count('test.same'))
        self.assertEqual(1, self.count('test.other'))
        self.assertIsNone(self.a.unsaved_since)

    def test_a_failed_reconcile_leaves_the_base_for_the_next(self):
        self.another_writer('test.other')
        self.a.state['audit'].append(self.event('test.mine'))
        with mock.patch.object(http_auth.Store, '_write', side_effect=OSError('disk full')):
            with self.assertRaises(http_auth.HttpError):
                self.reconcile()
        self.another_writer('test.third')
        self.reconcile()
        self.assertEqual(1, self.count('test.mine'))
        self.assertEqual(1, self.count('test.other'))
        self.assertEqual(1, self.count('test.third'))


class FirstPublication(AuditBase):
    """codexrev MUST 3: two Stores started before the file exists; the second carries its work onto the first file."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json'
        self.now = [1_800_000_000.0]

    def test_the_second_store_reconciles_onto_the_first_publication(self):
        first = http_auth.Store(self.path, clock=lambda: self.now[0])
        second = http_auth.Store(self.path, clock=lambda: self.now[0])
        self.assertFalse(self.path.exists())
        first.state['audit'].append(self.event('test.first'))
        first.save()
        second.state['audit'].append(self.event('test.second'))
        second.unsaved_since = self.now[0]
        second.refresh_authority(reload=True)
        self.assertEqual(1, self.count('test.first'))
        self.assertEqual(1, self.count('test.second'))
        self.assertIsNone(second.unsaved_since)


class RemovalAllowList(unittest.TestCase):
    """Neon S-1 and C7: a field's removal is never carried, and last_seen_at only ever moves earlier."""

    def test_removing_a_raw_deadline_or_a_restriction_is_not_carried(self):
        for key in ('issued_raw', 'last_used_raw', 'agent_raw_expires_at', 'agent_written_raw', 'must_change_password'):
            with self.subTest(key=key):
                record = {'id': 'x', key: 100}
                base = {'sessions': {'s': dict(record)}}
                mine = {'sessions': {'s': {'id': 'x'}}}
                theirs = {'sessions': {'s': dict(record)}}
                carried, dropped = http_auth.reconcile_states(base, mine, theirs)
                self.assertEqual(100, theirs['sessions']['s'].get(key))
                self.assertIn('sessions/s/' + key, dropped)

    def test_removing_any_field_of_a_record_is_not_carried(self):
        # The rule is general, not a list: a field nobody has listed is kept too.
        base = {'credentials': {'c': {'id': 'c', 'label': 'laptop', 'note': 'x'}}}
        mine = {'credentials': {'c': {'id': 'c', 'label': 'laptop'}}}
        theirs = {'credentials': {'c': {'id': 'c', 'label': 'laptop', 'note': 'x'}}}
        carried, dropped = http_auth.reconcile_states(base, mine, theirs)
        self.assertEqual('x', theirs['credentials']['c'].get('note'))
        self.assertIn('credentials/c/note', dropped)

    def test_removing_an_entry_of_a_collection_is_carried(self):
        base = {'sessions': {'s': {'id': 's'}, 't': {'id': 't'}}}
        mine = {'sessions': {'t': {'id': 't'}}}
        theirs = {'sessions': {'s': {'id': 's'}, 't': {'id': 't'}}}
        http_auth.reconcile_states(base, mine, theirs)
        self.assertNotIn('s', theirs['sessions'])

    def test_a_later_last_seen_at_never_replaces_an_earlier_one(self):
        base = {'agents': {'a': {'id': 'a', 'enabled': True, 'last_seen_at': '2026-12-01T00:00:00Z'}}}
        mine = {'agents': {'a': {'id': 'a', 'enabled': True, 'last_seen_at': '2026-12-01T00:10:00Z'}}}
        theirs = {'agents': {'a': {'id': 'a', 'enabled': True, 'last_seen_at': '2026-12-01T00:05:00Z'}}}
        http_auth.reconcile_states(base, mine, theirs)
        self.assertEqual('2026-12-01T00:05:00Z', theirs['agents']['a']['last_seen_at'])
        mine['agents']['a']['last_seen_at'] = 'not a time'
        http_auth.reconcile_states(base, mine, theirs)
        self.assertEqual('2026-12-01T00:05:00Z', theirs['agents']['a']['last_seen_at'])


class ReadSuperseded(LimitedHarness):
    """The field measurement (coordinator 17:27Z): from r2 a route's authority recheck refuses 503 when another process
    saved since the request began, so the agents page failed under a busy writer where main answered. A read now
    reloads and runs again; a write still refuses."""

    def setUp(self):
        super().setUp()
        self.token = self.login_with_session().data['session']['token']

    def save_mid_route(self, route, times=1):
        calls = []
        original = getattr(http_service.ApiHandler, route)

        def wrapped(handler, ctx):
            calls.append(1)
            if len(calls) <= times:
                other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
                other.state['activity_fixture_nonce'] = len(calls)
                other.save()                                   # another process saves during this route
            return original(handler, ctx)
        return calls, mock.patch.object(http_service.ApiHandler, route, wrapped)

    def test_a_read_whose_recheck_finds_a_newer_image_runs_again(self):
        calls, patch = self.save_mid_route('agents_list')
        with patch:
            response = self.request('GET', '/v1/agents', token=self.token)
        self.assertEqual(200, response.status, response.data)
        self.assertEqual(2, len(calls))
        self.assertEqual(1, self.store.state['activity_fixture_nonce'])   # the route ran on the newer image

    def test_the_retries_are_bounded(self):
        calls, patch = self.save_mid_route('agents_list', times=10)
        with patch:
            response = self.request('GET', '/v1/agents', token=self.token)
        self.assertEqual(503, response.status)
        self.assertEqual(http_service.READ_SUPERSEDED_RETRIES + 1, len(calls))

    def test_a_write_whose_recheck_finds_a_newer_image_still_refuses(self):
        calls, patch = self.save_mid_route('projects_create')
        with patch:
            response = self.request('POST', '/v1/projects', {'id': 'gamma', 'name': 'Gamma'}, token=self.token)
        self.assertEqual(503, response.status, response.data)
        self.assertEqual(1, len(calls))
        self.assertNotIn('gamma', disk(self.store).get('projects', {}))


class IdentityPins(unittest.TestCase):
    """Neon S-2: st_ino alone makes a different identity (mutant N9a)."""

    def test_only_st_ino_differs(self):
        info = _REAL_STAT(__file__)
        self.assertNotEqual(http_auth.Store._identity(info), http_auth.Store._identity(shifted(info, 'ino')))
        for field in _FIELDS:
            with self.subTest(field=field):
                self.assertNotEqual(http_auth.Store._identity(info), http_auth.Store._identity(shifted(info, field)))


if __name__ == '__main__':
    unittest.main()


class NoRouteRetry(LimitedHarness):
    """kittrial-5bb.592 r4 review (codexrev M1, coordinator ruling on fd794928: drop it). A generic GET/HEAD route
    retry restarts the handler, and with it a coordinator wait's own deadline. A route runs once: when its authority
    recheck finds that another process saved since the request began, the read answers 503 and is not run again."""

    def setUp(self):
        super().setUp()
        self.token = self.login_with_session().data['session']['token']

    def test_a_get_whose_recheck_finds_a_newer_image_runs_once_and_answers_503(self):
        calls = []
        original = http_service.ApiHandler.agents_list

        def wrapped(handler, ctx):
            calls.append(1)
            other = http_auth.Store(self.store.path, clock=lambda: self.tick[0])
            other.state['activity_fixture_nonce'] = len(calls)
            other.save()                                   # another process saves during this route
            return original(handler, ctx)
        with mock.patch.object(http_service.ApiHandler, 'agents_list', wrapped):
            response = self.request('GET', '/v1/agents', token=self.token)
        self.assertEqual(1, len(calls))
        self.assertEqual(503, response.status, response.data)
