"""Overview ranks first and reuses export data within the normal per-task gates."""
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import briefing
import http_service as web
import test_coordinator_rules_endpoint as helpers


class GroupingTests(unittest.TestCase):
    def test_bound_order_cache_and_failure_are_still_per_task(self):
        groups = []

        def batch(project, tasks):
            groups.append((project, tasks))
            return {t: {'waiting_since': t} for t in tasks if t != 't02'}

        backend = SimpleNamespace(task_detail=Mock(side_effect=AssertionError), task_details=batch)
        handler = object.__new__(web.ApiHandler)
        handler.backend = backend
        handler._principal = SimpleNamespace(user_id='u', credential_id='one')
        reads = []
        for p in ('one', 'two'):
            rows = [dict(id='t%02d' % i, assignee='me', review_state='none') for i in reversed(range(7))]
            if p == 'two':
                rows[0]['review_state'] = 'changes-requested'
            reads.append(({'id': p}, [], {'items': rows}))
        answer = handler._me_work_details(reads, 'me')
        self.assertEqual(groups, [('two', ['t06', 't00', 't01']),
                                  ('one', ['t%02d' % i for i in range(7)])])
        self.assertEqual(len(answer), 9)
        self.assertNotIn(('one', 't02'), answer)
        self.assertEqual(list(answer)[0], ('two', 't06'))
        self.assertEqual(answer['one', 't03']['waiting_since'], 't03')
        self.assertNotIn(('detail:t02', 'one'), handler._request_reads)
        handler._me_work_details(reads, 'me')
        self.assertEqual(groups[2:], [('one', ['t02'])])

    def test_only_request_and_shared_cache_misses_are_batched(self):
        handler = object.__new__(web.ApiHandler)
        batch = Mock(side_effect=lambda pid, tasks: {t: {} for t in tasks if t != 'failed'})
        handler.backend = SimpleNamespace(task_detail=Mock(side_effect=AssertionError),
                                          task_details=batch, READ_CACHE_SECONDS=20)
        handler._principal = SimpleNamespace(user_id='u', credential_id='one')
        handler.read_cache_lock = threading.Lock()
        def key(t):
            return ('u', 'one', 'pp', 'detail:' + t)
        handler._request_reads = {('detail:memo', 'pp'): {}}
        handler.read_cache = {key('live'): (101, {}, True), key('stale'): (100, {}, True),
                              key('changed'): (101, {}, False), key('old'): (101, {})}
        tasks = ['changed', 'failed', 'live', 'memo', 'old', 'stale']
        reads = [({'id': 'pp'}, [], {'items': [dict(id=t, assignee='me') for t in tasks]})]
        with patch.object(web.time, 'monotonic', return_value=100):
            details = handler._me_work_details(reads, 'me')
            batch.assert_called_once_with('pp', ['changed', 'failed', 'stale'])
            self.assertEqual(list(details), [('pp', t) for t in tasks if t != 'failed'])
            self.assertNotIn(key('failed'), handler.read_cache)
            self.assertNotIn(('detail:failed', 'pp'), handler._request_reads)
            handler._request_reads = {}
            handler._me_work_details(reads, 'me')
            batch.assert_called_with('pp', ['failed', 'memo'])

    def test_old_endpoint_and_malformed_sibling(self):
        backend = object.__new__(web.EndpointBackend)
        backend.actor_namespace = 'web'
        brief = {'review': {'pending_requests': [{'item': 'r'}]}}
        backend._run = Mock(return_value=brief)
        expected = backend.task_details('pp', ['a', 'b'])
        self.assertEqual(backend._run.call_count, 2)
        backend._run = Mock(return_value={'overview_briefs':
                                         {'a': json.dumps(brief), 'bad': '{', 'b': json.dumps(brief)}})
        self.assertEqual(backend.task_details('pp', ['a', 'bad', 'b']), expected)
        self.assertEqual(backend._run.call_count, 1)
        self.assertEqual(expected['b']['pending_request_ids'], ['r'])

    def test_legacy_first_refusal_does_not_suppress_other_tasks(self):
        backend = object.__new__(web.EndpointBackend)
        backend.actor_namespace = 'web'
        for error in (web.not_found('Task not found'), web.invalid('Malformed task')):
            with self.subTest(status=error.status):
                backend._run = Mock(side_effect=[error, {'review': {}}])
                self.assertEqual(list(backend.task_details('pp', ['gone', 'present'])), ['present'])
                self.assertEqual(backend._run.call_count, 2)
        backend._run = Mock(side_effect=web.uncertain('Unavailable'))
        with self.assertRaises(web.HttpError):
            backend.task_details('pp', ['a', 'b'])
        backend._run.assert_called_once()

    def test_kept_rows_do_not_export_again_during_classification(self):
        calls = []
        def run(argv):
            calls.append(argv)
            return '{"id":"pp-a","issue_type":"task"}'
        cache = dict(generation='current', rows=[dict(id='pp-a', issue_type='task')])
        with patch('read_cache.project_generation', return_value='current'):
            for _ in range(2):
                rows = briefing._overview_rows(Path('.'), Path('projects/pp'), 'pp', run, cache)
                self.assertEqual(rows[0]['id'], 'pp-a')
        self.assertEqual(calls.count(['export', '--all']), 0)

    def test_generation_changes_or_absence_discard_rows(self):
        path = Path('projects/other-directory')
        cache = {}
        snapshots = [dict(rows=[{'id': i}], generation=g)
                     for i, g in enumerate(('one', 'two', None, None))]
        with patch('read_cache.cached_export_snapshot', side_effect=snapshots) as fetch, \
                patch('read_cache.project_generation', side_effect=['one', 'two', None]) as generation, \
                patch('lifecycle.read_event_rows', side_effect=lambda run, rows: rows) as classify:
            seen = [briefing._overview_rows(path.parent.parent, path, 'pp', None, cache)[0]['id']
                    for _ in range(5)]
        self.assertEqual(seen, [0, 0, 1, 2, 3])
        self.assertEqual(fetch.call_count, 4)
        for call in fetch.call_args_list:
            self.assertEqual(call.kwargs['name'], 'pp')
        for call in generation.call_args_list:
            self.assertEqual(call.args[1], 'pp')
        self.assertEqual(classify.call_count, 5)


@unittest.skipUnless(helpers.fixture.endpoint, 'POSIX endpoint')
class GroupFaultTests(unittest.TestCase):
    def setUp(self):
        import endpoint
        self.endpoint = endpoint
        self.config = endpoint.AuthorityConfig('unused', service_namespace='web')
        self.tasks = ['pp-%d' % i for i in range(5)]
        self.request = dict(project='pp', actor='web/read', action='brief', attachments={},
                            args=[self.tasks[0], '--json', '--no-scores', '--items-limit', '1'],
                            overview_tasks=self.tasks)
        self.backend = object.__new__(web.EndpointBackend)
        self.backend.actor_namespace = 'web'

    def call(self, **kwargs):
        return self.endpoint.execute(Path('.'), self.request, self.config, **kwargs)

    def test_duplicate_success_and_failure_are_each_read_once(self):
        self.tasks[:] = ['pp-0', 'pp-1', 'pp-1', 'pp-0', 'pp-2']
        ok = dict(returncode=0, stdout='{}')
        with patch.object(self.endpoint, '_execute', side_effect=[ok, ValueError('missing'), ok]) as read:
            answer = self.call()
        self.assertEqual([c.args[1]['args'][0] for c in read.call_args_list], ['pp-0', 'pp-1', 'pp-2'])
        self.assertEqual(json.loads(answer['stdout'])['overview_briefs'], {'pp-0': '{}', 'pp-2': '{}'})

    def test_history_collection_cannot_be_hidden_in_a_group(self):
        self.request['web_history_limit'] = 1
        with self.assertRaisesRegex(ValueError, 'Overview briefs'):
            self.call()

    def test_group_rejects_every_caller_field_and_route_option(self):
        # A-KS34-05 (M-B6): each clause of the gate alone refuses the group, before any brief is read.
        import jjbp_interface_drafts
        cases = ((dict(authority={'session_hash': 'x'}), {}), (dict(authority='bad'), {}),
                 (dict(operation_id='op'), {}), ({}, dict(key_projects={'pp'})),
                 ({}, dict(key_principal='alice')), ({}, dict(frame=b'frame')),
                 ({}, dict(_jjbp_wrapper=jjbp_interface_drafts.running_program_file())))
        with patch.object(self.endpoint, '_execute') as read:
            for fields, options in cases:
                with self.subTest(fields=fields, options=options), \
                        self.assertRaisesRegex(ValueError, 'Overview briefs'):
                    self.endpoint.execute(Path('.'), dict(self.request, **fields), self.config, **options)
        read.assert_not_called()

    def test_group_rejects_required_authority(self):
        with patch.object(self.endpoint, '_execute') as read, self.assertRaisesRegex(ValueError, 'web service'):
            self.call(require_authority=True)
        read.assert_not_called()

    def test_group_arguments_must_match_first_task_and_flags(self):
        with patch.object(self.endpoint, '_execute') as read:
            for index in (0, -1):
                original = self.request['args'][index]
                self.request['args'][index] = 'pp-other' if index == 0 else '2'
                with self.assertRaisesRegex(ValueError, 'Overview tasks'):
                    self.call()
                self.request['args'][index] = original
            read.assert_not_called()

    def test_invalid_id_refuses_before_any_brief(self):
        with patch.object(self.endpoint, '_execute') as read:
            for bad in (123, 'invalid id'):
                self.tasks[-1] = bad
                with self.assertRaises(ValueError):
                    self.call()
            read.assert_not_called()

    def test_broken_settings_reach_main_and_log_like_one_brief(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            metadata = root / 'projects/pp/.beads'
            metadata.mkdir(parents=True)
            (metadata / 'metadata.json').write_text('{}')
            (root / 'deployment.private.json').write_text('{broken')
            argv = ['endpoint', '--root', folder, '--authority-store', str(root / 'state'),
                    '--service-namespace', 'web']
            single = dict(self.request)
            del single['overview_tasks']
            logs = []
            for request in (single, self.request):
                with patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                        patch.object(sys, 'stdout', io.StringIO()) as output, \
                        patch.object(self.endpoint, '_execute', wraps=self.endpoint._execute) as read:
                    self.endpoint.main()
                read.assert_called_once()
                reply = json.loads(output.getvalue())
                self.assertEqual(reply['fault'], 'configuration')
                self.backend._ask = Mock(return_value=reply)
                with patch.object(sys, 'stderr', io.StringIO()) as log, self.assertRaises(web.HttpError) as error:
                    self.backend._endpoint('brief', 'pp', 'web/read', request['args'])
                self.assertEqual(error.exception.status, 503)
                logs.append(log.getvalue())
            self.assertIn('configuration:', logs[0])
            self.assertEqual(logs[0], logs[1])

    def test_configuration_error_after_success_aborts_group(self):
        error = PermissionError(13, 'denied', 'deployment.private.json')
        with patch.object(self.endpoint, '_execute', side_effect=[dict(returncode=0, stdout='{}'), error]) as read:
            with self.assertRaises(PermissionError) as refused:
                self.call()
            self.assertIs(refused.exception, error)
            self.assertEqual(read.call_count, 2)

    def test_first_stop_matches_one_brief(self):
        import interface_lock
        single = dict(self.request)
        del single['overview_tasks']
        for failure in (subprocess.TimeoutExpired('bd', 1), TimeoutError('lock'), interface_lock.Busy('busy'),
                        dict(returncode=75), dict(returncode=124), dict(returncode=2, records_status=503)):
            with self.subTest(failure=failure), patch.object(self.endpoint, '_execute', side_effect=[failure]*2) as read:
                if isinstance(failure, (subprocess.TimeoutExpired, TimeoutError)):
                    with self.assertRaises(type(failure)) as refused:
                        self.call()
                    self.assertIs(refused.exception, failure)
                    read.assert_called_once()
                else:
                    expected = self.endpoint.execute(Path('.'), single, self.config)
                    self.assertEqual(self.call(), expected)
                    self.assertEqual(read.call_count, 2)
                    self.backend._ask = Mock(return_value=expected)
                    with self.assertRaises(web.HttpError):
                        self.backend.task_details('pp', self.tasks)
                    self.backend._ask.assert_called_once()

    def test_third_stop_keeps_two_and_logs_only_fixed_reason(self):
        import interface_lock
        ok = dict(returncode=0, stdout='{}')
        for failure, reason in ((subprocess.TimeoutExpired('bd', 1), 'timeout'), (TimeoutError('/lock'), 'busy'),
                                (interface_lock.Busy('pp-2'), 'busy'), (dict(returncode=75), 'busy'),
                                (dict(returncode=124), 'timeout'), (dict(returncode=2, records_status=503), 'busy')):
            with self.subTest(failure=failure), \
                    patch.object(self.endpoint, '_execute', side_effect=[ok, ok, failure, ok, ok]) as read:
                reply = self.call()
                self.assertEqual(read.call_count, 3)
                self.assertEqual(json.loads(reply['stdout']), dict(overview_stopped=reason,
                                 overview_briefs={t: '{}' for t in self.tasks[:2]}))
                self.backend._ask = Mock(return_value=reply)
                with patch.object(sys, 'stderr', io.StringIO()) as log:
                    self.assertEqual(list(self.backend.task_details('pp', self.tasks)), self.tasks[:2])
                self.assertEqual(log.getvalue().splitlines(), ['Overview briefs stopped: ' + reason])
                self.backend._ask.assert_called_once()

    def test_ordinary_failures_stay_local(self):
        with patch.object(self.endpoint, '_execute', side_effect=[
                ValueError('missing'), dict(returncode=2), dict(returncode=0, stdout='{}'),
                FileNotFoundError(2, 'gone', 'other'), dict(returncode=0, stdout='{}')]):
            self.assertEqual(json.loads(self.call()['stdout']), {'overview_briefs': {'pp-2': '{}', 'pp-4': '{}'}})


@unittest.skipUnless(helpers.fixture.endpoint and helpers.fixture.BD, 'requires POSIX and real bd')
class CanonicalTests(helpers.RulesHelpers, unittest.TestCase):
    def test_kept_export_full_brief_parity_and_independent_refusals(self):
        import endpoint
        import read_cache
        a, b = self.task('First', 'worker'), self.task('Second')
        self.contribute(a, 'worker')
        config = endpoint.AuthorityConfig(str(self.root / 'http-state.json'), service_namespace='web')
        def request(t):
            return dict(project='pp', action='brief', actor='web/read',
                        args=[t, '--json', '--no-scores', '--items-limit', '1'], attachments={})
        def call(r):
            return endpoint.execute(self.root, r, authority_config=config)
        expected = {t: call(request(t))['stdout'] for t in (a, b)}
        group = dict(request(a), overview_tasks=[a, 'pp-absent', b])
        with patch.object(read_cache, 'project_generation', return_value='a'*32):
            read_cache.cached_export_rows(self.root, self.project, lambda args: self.r.bd(*args).stdout)
            with patch.object(read_cache, '_miss', side_effect=AssertionError('extra export')), \
                    patch.object(endpoint.native, 'run', wraps=endpoint.native.run) as native_run, \
                    patch.object(endpoint, 'guarded_write', wraps=endpoint.guarded_write) as gate:
                reply = call(group)
        self.assertEqual(sum(c.args[0][-2:] == ['export', '--all'] for c in native_run.call_args_list), 0)
        self.assertEqual(json.loads(reply['stdout'])['overview_briefs'], expected)
        self.assertEqual([c.args[1]['args'][0] for c in gate.call_args_list], [a, 'pp-absent', b])
        with self.assertRaises(ValueError):
            call(dict(group, overview_tasks=[a]*11))
        with self.assertRaises(ValueError):
            endpoint.execute(self.root, dict(group, actor='reader'))


if __name__ == '__main__':
    unittest.main()
