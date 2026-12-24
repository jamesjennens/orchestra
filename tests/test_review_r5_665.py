"""Regressions for the final .665 review round."""
import copy
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import http_service
import overdue_inbox
import wake_delivery
from fixture_owed_665 import OwedFixtureMixin
from fixture_posix_665 import POSIX_INBOX, LINUX_WATCH
from test_http_web import TeamHarness
import test_lane_nudge_carrier as carrier_tests


class RouteRegressions(OwedFixtureMixin, TeamHarness):
    def setUp(self):
        super().setUp()
        self.wait('coordinator', waiting_on_actor=self.ids['olive'])

    def enroll(self, kind='parked'):
        made = self.request('POST', '/v1/agents', {'name': 'R5Carrier', 'working_directory': '/tmp/r5',
                            'projects': [self.project], 'scopes': ['nudges']}, token=self.olive)
        self.assertEqual(201, made.status, made.data)
        secret = made.data['credential']['secret']
        base = '/v1/projects/%s/wake-requests' % self.project
        binding = {'recipient': self.ids['olive'], 'carrier': made.data['agent']['id'], 'kind': kind}
        if kind == 'inbox':
            binding['unix_uid'] = 1234
        result = self.request('PUT', base + '/enrollment', binding, token=self.olive)
        self.assertEqual(200, result.status, result.data)
        return base, secret

    def test_damaged_reconciliation_never_hides_display(self):
        self.owed(self.olive)
        before = copy.deepcopy(self.service.state['wake_owed_crossings'])
        cases = [(field, 'block', damage) for field in wake_delivery.STORE_FIELDS
                 for damage in ([], 'x', None)]
        cases += [('wake_requests', 'entry', 5), ('wake_requests', 'entry', {}),
                  ('wake_retired_requests', 'entry', 5), ('wake_owed_crossings', 'crossing', {}),
                  ('wake_owed_crossings', 'crossing', 5), ('wake_owed_crossings', 'crossing', []),
                  ('wake_ended_enrollments', 'block', [1]), ('wake_enrollments', 'entry', 5)]
        for field, kind, damage in cases:
            for route in ('owed', 'attention'):
                with self.subTest(field=field, kind=kind, damage=damage, route=route):
                    state = copy.deepcopy(self.service.state)
                    if kind == 'crossing':
                        key = next(iter(self.service.state[field]))
                        self.service.state[field][key] = damage
                    elif kind == 'entry':
                        self.service.state[field] = {'damaged': damage}
                    else:
                        self.service.state[field] = damage
                    prior = copy.deepcopy(self.service.state['wake_owed_crossings'])
                    response = (self.owed(self.olive) if route == 'owed' else self.request(
                        'GET', '/v1/projects/%s/attention' % self.project, token=self.olive))
                    after = copy.deepcopy(self.service.state['wake_owed_crossings'])
                    self.service.state.clear(); self.service.state.update(state)
                    self.assertEqual(200, response.status, response.data)
                    self.assertTrue(response.data.get('wake_error'), response.data)
                    self.assertEqual(prior, after)
        self.assertEqual(before, self.service.state['wake_owed_crossings'])
        for exc in (IndexError, AttributeError):
            for route in ('owed', 'attention'):
                with self.subTest(exc=exc, route=route), mock.patch.object(
                        http_service.ApiHandler, '_reconcile_owed_snapshot', side_effect=exc('fixture')):
                    response = (self.owed(self.olive) if route == 'owed' else self.request(
                        'GET', '/v1/projects/%s/attention' % self.project, token=self.olive))
                    self.assertEqual(200, response.status, response.data)
                    self.assertTrue(response.data.get('wake_error'), response.data)

    def test_attention_preserves_pending_owed_request(self):
        base, secret = self.enroll()
        counts = []
        for _ in range(3):
            feed = self.request('GET', base, token=secret)
            self.assertEqual(200, feed.status, feed.data)
            counts.append(len([x for x in feed.data['items'] if x['reason'] == 'owed-threshold']))
            attention = self.request('GET', '/v1/projects/%s/attention' % self.project, token=self.olive)
            self.assertEqual(200, attention.status, attention.data)
        self.assertEqual([1, 1, 1], counts)

    def test_accepted_crossing_survives_next_feed(self):
        base, secret = self.enroll()
        ordinary = {'project': self.project, 'recipient': self.ids['olive'], 'task': self.task,
                    'source': 'ordinary', 'reason': 'assignment', 'role': 'member'}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [ordinary], 'complete': True}):
            feed = self.request('GET', base, token=secret)
            move = next(x for x in feed.data['items'] if x['reason'] == 'assignment')
            path = base + '/' + move['id']
            lease = self.request('POST', path + '/claim', {}, token=secret).data['lease']
            self.assertEqual(200, self.request('POST', path + '/begin', {'lease': lease}, token=secret).status)
            self.assertEqual(200, self.request('POST', path + '/outcome', {'lease': lease, 'result': 'inactive'}, token=secret).status)
            self.assertTrue(self.rows_for(self.owed(self.olive))[0].get('inactive'))
            self.clock[0] += 1
            feed = self.request('GET', base, token=secret)
            offer = next(x for x in feed.data['items'] if x['reason'] == 'owed-threshold')
            path = base + '/' + offer['id']
            lease = self.request('POST', path + '/claim', {}, token=secret).data['lease']
            self.assertEqual(200, self.request('POST', path + '/begin', {'lease': lease}, token=secret).status)
            self.assertEqual(200, self.request('POST', path + '/outcome', {'lease': lease, 'result': 'accepted'}, token=secret).status)
            self.assertFalse(self.rows_for(self.owed(self.olive))[0].get('inactive', False))
            self.request('GET', base, token=secret)
            self.assertEqual('accepted', self.service.state['wake_requests'][offer['id']]['state'])
            self.assertFalse(self.rows_for(self.owed(self.olive))[0].get('inactive', False))

    def test_disabled_inbox_does_not_count_as_live(self):
        self.enroll('inbox')
        response = self.owed(self.olive)
        self.assertEqual('no-live-carrier', self.rows_for(response)[0].get('undelivered'))
        self.service.inbox_wakes_enabled = True
        response = self.owed(self.olive)
        self.assertNotEqual('no-live-carrier', self.rows_for(response)[0].get('undelivered'))

    def test_reconciliation_save_timeout_keeps_display(self):
        healthy = self.owed(self.olive)
        self.service.state['wake_requests'] = {}
        self.service.state['wake_owed_crossings'] = {}
        self.service.state['wake_undelivered'] = {}
        original = http_service.ApiHandler._save_wake_queue
        def fail_reconciliation_save(handler, state, queue):
            with mock.patch.object(self.service.store, 'save', side_effect=TimeoutError('save')):
                return original(handler, state, queue)
        with mock.patch.object(http_service.ApiHandler, '_save_wake_queue', autospec=True,
                               side_effect=fail_reconciliation_save):
            result = self.owed(self.olive)
        self.assertEqual(200, result.status, result.data)
        self.assertTrue(result.data.get('wake_error'), result.data)
        self.assertEqual(healthy.data['items'][0]['task'], result.data['items'][0]['task'])


class FeedRegressions(carrier_tests.CarrierCase):
    def test_inbox_ordinary_move_is_not_stored_or_counted(self):
        secret, carrier = self.carrier()
        base = '/v1/projects/%s/wake-requests' % self.project
        actor = self.ids['carl']
        self.assertEqual(200, self.request('PUT', base + '/enrollment',
                         {'recipient': actor, 'carrier': carrier, 'kind': 'inbox', 'unix_uid': 1234},
                         token=self.tokens['carl']).status)
        self.service.inbox_wakes_enabled = True
        move = {'project': self.project, 'recipient': actor, 'task': self.project + '-ordinary',
                'source': 'episode', 'reason': 'assignment', 'role': 'member'}
        with mock.patch.object(self.backend, 'wake_snapshot', return_value={'items': [move], 'complete': True}), \
             mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': [], 'complete': True}):
            feed = self.request('GET', base, token=secret)
        self.assertEqual(200, feed.status, feed.data)
        self.assertEqual(300, feed.data['poll_after'])
        self.assertFalse(any(row.get('task') == move['task'] for row in self.service.state.get('wake_requests', {}).values()))

    def test_owed_offer_has_fresh_age(self):
        secret, carrier = self.carrier()
        base = '/v1/projects/%s/wake-requests' % self.project
        actor = self.ids['carl']
        self.assertEqual(200, self.request('PUT', base + '/enrollment',
                         {'recipient': actor, 'carrier': carrier, 'kind': 'parked'}, token=self.tokens['carl']).status)
        from datetime import datetime, timezone, timedelta
        since = (datetime.fromtimestamp(self.service._now(), timezone.utc) - timedelta(hours=2)).isoformat()
        row = {'task': self.project + '-age', 'source': 'episode', 'since': since, 'age_seconds': 7200}
        with mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': [row], 'complete': True}):
            first = self.request('GET', base, token=secret)
            row['age_seconds'] = 7300
            second = self.request('GET', base, token=secret)
        first_owed = next(x for x in first.data['items'] if x['reason'] == 'owed-threshold')
        second_owed = next(x for x in second.data['items'] if x['reason'] == 'owed-threshold')
        self.assertEqual(7200, first_owed.get('age_seconds'))
        self.assertEqual(7300, second_owed.get('age_seconds'))

    def test_unknown_age_preserves_only_affected_task(self):
        secret, carrier = self.carrier()
        base = '/v1/projects/%s/wake-requests' % self.project
        actor = self.ids['carl']
        self.assertEqual(200, self.request('PUT', base + '/enrollment',
                         {'recipient': actor, 'carrier': carrier, 'kind': 'parked'}, token=self.tokens['carl']).status)
        from datetime import datetime, timezone, timedelta
        since = (datetime.fromtimestamp(self.service._now(), timezone.utc) - timedelta(hours=2)).isoformat()
        rows = [dict(task=self.project + '-' + n, source=n, since=since, age_seconds=7200) for n in ('one', 'two')]
        with mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': rows, 'complete': True}):
            first = self.request('GET', base, token=secret)
        self.assertEqual(2, len([x for x in first.data['items'] if x['reason'] == 'owed-threshold']))
        with mock.patch.object(self.backend, 'owed_for_wake', return_value={'items': [dict(rows[0], age_seconds=None)], 'complete': True}):
            self.request('GET', base, token=secret)
        states = {r['task']: r['state'] for r in self.service.state['wake_requests'].values() if r.get('reason') == 'owed-threshold'}
        self.assertEqual('pending', states[rows[0]['task']])
        self.assertEqual('withdrawn', states[rows[1]['task']])


@unittest.skipUnless(POSIX_INBOX, 'requires a POSIX host for the missing-POSIX simulation')
class MissingPosixRegression(unittest.TestCase):
    def test_r4_scope_test_has_no_missing_posix_errors(self):
        import subprocess
        import sys
        source = r"""
import json, os, sys, unittest
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.getcwd(), 'tests'))
sys.modules['endpoint'] = None
for name in ('O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK', 'mkfifo', 'getuid', 'geteuid', 'getgid', 'getegid'):
    if hasattr(os, name):
        delattr(os, name)
suite = unittest.defaultTestLoader.loadTestsFromName('tests.test_review_r4_665.OwedScopeConsistency')
result = unittest.TestResult()
suite.run(result)
print(json.dumps({'errors': len(result.errors), 'failures': len(result.failures), 'skipped': len(result.skipped)}))
"""
        import json
        run = subprocess.run([sys.executable, '-c', source], capture_output=True, text=True, timeout=90)
        self.assertEqual(0, run.returncode, run.stderr)
        result = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(0, result['errors'], result)
        self.assertEqual(0, result['failures'], result)
        self.assertEqual(1, result['skipped'], result)


@unittest.skipUnless(POSIX_INBOX, 'requires POSIX inbox')
class InboxRegressions(unittest.TestCase):
    def adapter(self, root, cap=65536):
        data = Path(root) / 'data'; data.mkdir(mode=0o700)
        registry = Path(root) / 'registry'; registry.mkdir(mode=0o700)
        adapter = overdue_inbox.Inbox({'a': {'uid': os.getuid(), 'path': str(data)}}, registry_dir=str(registry))
        adapter.max_bytes = cap
        return adapter, data

    def offer(self):
        return {'recipient': 'a', 'unix_uid': os.getuid(), 'reason': 'owed-threshold', 'task': 'p-1', 'age_seconds': 2700}

    def test_prewrite_refusals_retry_and_postwrite_is_unknown(self):
        for cap in (2097152, 'bad'):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as root:
                adapter, data = self.adapter(root, cap)
                self.assertEqual('unavailable', adapter.deliver_offer(self.offer()))
                self.assertFalse((data / 'inbox').exists())
        with tempfile.TemporaryDirectory() as root:
            adapter, data = self.adapter(root)
            data.chmod(0o750)
            self.assertEqual('unavailable', adapter.deliver_offer(self.offer()))
            self.assertFalse((data / 'inbox').exists())
            data.chmod(0o700)
            with mock.patch.object(overdue_inbox.os, 'fsync', side_effect=OSError('fixture')):
                self.assertEqual('unknown', adapter.deliver_offer(self.offer()))

    def test_bad_cap_refused_at_start(self):
        import io
        import json
        from contextlib import contextmanager
        from tools import wake_carrier
        with tempfile.TemporaryDirectory() as root:
            config = {'inbox_bindings': {'a': {'uid': os.getuid(), 'path': root}},
                      'inbox_max_bytes': 2097152, 'server': 'unused', 'token': 'unused', 'project': 'p'}
            @contextmanager
            def config_file(_path):
                yield io.StringIO(json.dumps(config))
            with mock.patch.object(wake_carrier, 'open_config', config_file), \
                 mock.patch.object(overdue_inbox.Inbox, '_bind_user'), \
                 mock.patch.object(wake_carrier, 'Client', side_effect=AssertionError('carrier started')):
                with self.assertRaises(ValueError):
                    wake_carrier.main(['--config', str(Path(root) / 'config')])

    def test_binding_is_not_published_if_file_fsync_fails(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(overdue_inbox.os, 'fsync', side_effect=OSError('fixture')):
                with self.assertRaises(OSError):
                    overdue_inbox.Inbox._bind_user('a', root)
            self.assertFalse((Path(root) / 'inbox-binding.json').exists())

    def test_empty_binding_reports_damage(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'inbox-binding.json'
            path.touch(mode=0o600)
            try:
                overdue_inbox.Inbox._bind_user('a', root)
            except ValueError as exc:
                self.assertEqual('Inbox user binding is damaged', str(exc))
            else:
                self.fail('empty binding accepted')


@unittest.skipUnless(LINUX_WATCH, 'requires Linux inbox watch')
class WatchRegressions(unittest.TestCase):
    def test_ignored_watch_event_raises(self):
        import inbox_watch
        watch = inbox_watch.Watch.__new__(inbox_watch.Watch)
        watch.fd = 123
        event = inbox_watch._EVENT.pack(1, 0x00008000, 0, 0)
        with mock.patch.object(inbox_watch.select, 'select', return_value=([watch.fd], [], [])), \
             mock.patch.object(inbox_watch.os, 'read', return_value=event):
            with self.assertRaises(OSError):
                watch.wait(0)

    def test_replaced_directory_ends_watch(self):
        import inbox_watch
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / 'inboxdir'; directory.mkdir(mode=0o700)
            watch = inbox_watch.Watch(directory)
            try:
                shutil.rmtree(directory); directory.mkdir(mode=0o700)
                with self.assertRaises(OSError):
                    watch.wait(2)
            finally:
                watch.close()
