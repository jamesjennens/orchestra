"""Host reads display existing status and never mutate the service wake ledger."""
import copy
import json
import os
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
try:
    import endpoint
except ImportError:
    endpoint = None
import http_auth
import work
from test_owed_r2_664 import EndpointOwedActionTests, append_wait, make_open_task


@unittest.skipUnless(endpoint is not None, 'endpoint imports fcntl (POSIX-only)')
class HostReconciliationBoundary(EndpointOwedActionTests):
    def test_host_owed_and_attention_do_not_write_an_unreconciled_mark(self):
        now = datetime.now(timezone.utc)
        row = make_open_task('alpha-old', 'worker-b', now - timedelta(hours=2))
        append_wait(row, 'worker-b', 'worker-a', now - timedelta(hours=1))
        self.rows = [row]
        state_path = self.root / 'http-state.json'
        state_path.write_text(json.dumps(http_auth._blank_state()), encoding='utf-8')
        before = state_path.read_bytes()
        for action, args in (('owed', ['--json']), ('work', ['--attention', '--json'])):
            result = endpoint.execute(self.root, {'project': self.project, 'actor': 'worker-a',
                                                  'action': action, 'args': args})
            self.assertEqual(0, result['returncode'], result)
            self.assertEqual(before, state_path.read_bytes())
            self.assertNotIn('no-live-carrier', result['stdout'])

    def test_host_attention_displays_existing_only_for_the_caller(self):
        now = datetime.now(timezone.utc)
        row = make_open_task('alpha-1', 'worker-b', now - timedelta(hours=2))
        append_wait(row, 'worker-b', 'worker-a', now - timedelta(hours=1))
        key = json.dumps(['alpha', 'worker-a', 'alpha-1'], separators=(',', ':'))
        state = {'wake_undelivered': {key: 'no-live-carrier'}}
        before = copy.deepcopy(state)
        result = work.queue([row], 'worker-a', ['--attention', '--json'], operators=['ops-owner'],
                            project_id='alpha', now=now, authority_state=state)
        [entry] = [item for item in result['items'] if item['task'] == 'alpha-1']
        self.assertEqual('no-live-carrier', entry.get('undelivered'))
        other = work.queue([row], 'worker-c', ['--attention', '--json'], operators=['ops-owner'],
                           project_id='alpha', now=now, authority_state=state)
        self.assertNotIn('undelivered', other['items'][0])
        self.assertEqual(before, state)

    def test_host_commands_display_existing_mark_without_writing_it(self):
        now = datetime.now(timezone.utc)
        row = make_open_task('alpha-stored', 'worker-b', now - timedelta(hours=2))
        append_wait(row, 'worker-b', 'worker-a', now - timedelta(hours=1))
        self.rows = [row]
        state = http_auth._blank_state()
        key = json.dumps(['alpha', 'worker-a', 'alpha-stored'], separators=(',', ':'))
        state['wake_undelivered'] = {key: 'no-live-carrier'}
        state_path = self.root / 'http-state.json'
        state_path.write_text(json.dumps(state), encoding='utf-8')
        before = state_path.read_bytes()
        for action, args in (('owed', ['--json']), ('work', ['--attention', '--json'])):
            result = endpoint.execute(self.root, {'project': self.project, 'actor': 'worker-a',
                                                  'action': action, 'args': args})
            self.assertEqual(0, result['returncode'], result)
            self.assertIn('no-live-carrier', result['stdout'])
            self.assertEqual(before, state_path.read_bytes())

    def test_host_commands_read_configured_state_without_writing_it(self):
        now = datetime.now(timezone.utc)
        row = make_open_task('alpha-configured', 'worker-b', now - timedelta(hours=2))
        append_wait(row, 'worker-b', 'worker-a', now - timedelta(hours=1))
        self.rows = [row]
        state = http_auth._blank_state()
        key = json.dumps(['alpha', 'worker-a', 'alpha-configured'], separators=(',', ':'))
        state['wake_undelivered'] = {key: 'no-live-carrier'}
        state_path = self.root / 'configured-state.json'
        state_path.write_text(json.dumps(state), encoding='utf-8')
        config_path = self.root / 'deployment.private.json'
        config = json.loads(config_path.read_text(encoding='utf-8'))
        config['http_state'] = str(state_path)
        config_path.write_text(json.dumps(config), encoding='utf-8')
        before = state_path.read_bytes()
        for action, args in (('owed', ['--json']), ('work', ['--attention', '--json'])):
            result = endpoint.execute(self.root, {'project': self.project, 'actor': 'worker-a',
                                                  'action': action, 'args': args})
            self.assertEqual(0, result['returncode'], result)
            self.assertIn('no-live-carrier', result['stdout'])
            self.assertEqual(before, state_path.read_bytes())


class EndpointAvailabilityContracts(unittest.TestCase):
    def test_host_boundary_loads_and_skips_when_endpoint_unavailable(self):
        import subprocess
        import sys
        code = '''
import sys, unittest
sys.modules['endpoint'] = None
suite = unittest.defaultTestLoader.loadTestsFromName(
    'test_host_reconcile_boundary_665.HostReconciliationBoundary')
result = unittest.TextTestRunner().run(suite)
if not result.wasSuccessful() or result.testsRun == 0 or len(result.skipped) != result.testsRun:
    sys.exit(1)
'''
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root), str(root / 'tests'))))
        run = subprocess.run([sys.executable, '-c', code], cwd=str(root), env=env,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)

    def test_fixture_module_does_not_expose_inherited_tests(self):
        suite = unittest.defaultTestLoader.loadTestsFromName('fixture_owed_665')
        self.assertEqual(0, suite.countTestCases())

    def test_posix_inbox_contracts_skip_without_posix_primitives(self):
        import subprocess
        import sys
        code = '''
import os, sys, unittest
sys.modules['endpoint'] = None
sys.modules['fcntl'] = None
for name in ('getuid', 'O_NOFOLLOW', 'O_DIRECTORY'):
    if hasattr(os, name):
        delattr(os, name)
names = [
    'test_inbox_carrier_665.InboxAdapterContracts.test_two_actors_cannot_share_a_unix_user',
    'test_inbox_carrier_665.InboxAdapterContracts.test_separate_carrier_configs_cannot_bind_one_user_to_two_actors',
    'test_inbox_carrier_665.InboxAdapterContracts.test_failed_append_is_an_unknown_terminal_outcome_not_retryable',
    'test_inbox_end_to_end_665.InboxEndToEnd.test_carrier_append_wakes_watcher_and_clears_owed_marker',
    'test_overdue_inbox_665.OverdueInboxContracts.test_bounded_rotation',
    'test_overdue_inbox_665.OverdueInboxContracts.test_only_task_id_and_age_are_appended_at_0600',
    'test_overdue_inbox_665.OverdueInboxContracts.test_inbox_size_cap_cannot_be_disabled_by_configuration',
    'test_overdue_inbox_665.InboxSafetyR2.test_symlink_inbox_refused',
    'test_inbox_watch_665.WatchContract.test_watch_wakes_on_a_completed_append',
    'test_owed_reconciliation_665.ReconcileDeliveryStatus.test_real_inbox_append_clears_existing_undelivered',
    'test_owed_reconciliation_665.ReconcileDeliveryStatus.test_unattempted_request_survives_end_and_reenrollment_without_new_identity',
]
suite = unittest.defaultTestLoader.loadTestsFromNames(names)
missing = []
for group in suite:
    for test in group:
        method = getattr(test, test._testMethodName, None)
        if not (getattr(type(test), '__unittest_skip__', False) or getattr(method, '__unittest_skip__', False)):
            missing.append(test.id())
if missing:
    print('missing skips:', ', '.join(missing))
    sys.exit(1)
'''
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root), str(root / 'tests'))))
        run = subprocess.run([sys.executable, '-c', code], cwd=str(root), env=env,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
