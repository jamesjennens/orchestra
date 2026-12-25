"""The real endpoint entry boundary; its tracker snapshot alone is modeled here."""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import context_find
from test_context_find import row, ACTOR


@unittest.skipUnless(os.name == 'posix', 'canonical endpoint is a POSIX server')
class EndpointFindTests(unittest.TestCase):
    def setUp(self):
        if _endpoint_module is None: self.skipTest('endpoint imports fcntl (POSIX-only)')  # see its guarded import
        import endpoint
        from test_endpoint_authority_block import EndpointHarness, PROJECT
        self.endpoint, self.project = endpoint, PROJECT
        self.case = EndpointHarness('runTest')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.rows = [row('pp-1'), row('pp-2')]
        self.snapshot = mock.patch('read_cache.cached_export_snapshot',
                                   side_effect=lambda *a, **kw: {'rows': copy.deepcopy(self.rows), 'generation': 'g1'})
        self.cache = self.snapshot.start(); self.addCleanup(self.snapshot.stop)
        p = mock.patch('read_cache.project_generation', return_value='g1')
        p.start(); self.addCleanup(p.stop)

    def request(self, args=None, **extra):
        return dict({'project': self.project, 'actor': ACTOR, 'action': 'find',
                     'args': args or ['orthogonal', '--json'], 'attachments': {}}, **extra)

    def execute(self, request=None, **kwargs):
        return self.endpoint.execute(self.case.root, request or self.request(), **kwargs)

    def test_endpoint_one_loaded_snapshot_and_json_envelope(self):
        answer = self.execute()
        self.assertEqual(0, answer['returncode'], answer)
        body = json.loads(answer['stdout'])
        self.assertEqual(2, body['total'])
        self.assertEqual('current', body['stale'])
        self.assertEqual(1, self.cache.call_count)
        self.assertLessEqual(len(answer['stdout'].encode()), 16384)
        self.assertEqual([], self.case.tracker.writes)

    def test_default_find_reads_decisions_without_web_authority_state(self):
        self.rows.append(row('pp-3', issue_type='decision'))
        path = self.case.root / 'http-state.json'
        for contents in (None, b'{"schema_version": 999}', b'\xff'):
            with self.subTest(contents=contents):
                if contents is not None:
                    path.write_bytes(contents)
                body = json.loads(self.execute()['stdout'])
                self.assertEqual({'task:pp-1', 'task:pp-2', 'task:pp-3'},
                                 {item['pointer'] for item in body['items']})
                decision = next(item for item in body['items'] if item['kind'] == 'decision')
                self.assertEqual('not-attested', decision['state'])
                self.assertEqual('current', body['stale'])

    def test_web_authority_state_is_read_twice_for_multiple_decisions(self):
        from http_authority import read_state, SCHEMA_VERSION
        self.rows = [row('pp-%d' % n, issue_type='decision') for n in range(6)]
        path = self.case.root / 'http-state.json'
        path.write_text(json.dumps({'schema_version': SCHEMA_VERSION}))
        with mock.patch('http_authority.read_state', wraps=read_state) as read:
            body = json.loads(self.execute()['stdout'])
        self.assertEqual(6, body['total'])
        self.assertEqual([mock.call(path), mock.call(path)], read.call_args_list)

    def test_web_attestation_is_unknown_with_unavailable_or_malformed_authority(self):
        import test_decision_attest as attest
        from http_authority import SCHEMA_VERSION
        decision = row('pp-3', issue_type='decision')
        journal = attest.Case('runTest')
        journal.journal = self.case.root / 'projects' / self.project
        journal.seq = 0
        journal.attest(decision, attest.OWNER, project=self.project)
        self.rows.append(decision)
        path = self.case.root / 'http-state.json'
        valid = dict(attest.web_state(), schema_version=SCHEMA_VERSION)
        valid['memberships'][self.project] = valid['memberships'].pop(attest.PROJECT)
        path.write_text(json.dumps(valid))
        request = self.request(['orthogonal', '--limit', '1', '--json'])
        current = json.loads(self.execute(request)['stdout'])
        self.assertEqual('counts', current['items'][0]['state'])
        self.assertIsNotNone(current['cursor'])
        path.unlink()
        nested_depth = 100000
        bad_states = (None, '{"schema_version":99}',
                      '{"nested":' + '[' * nested_depth + '0' + ']' * nested_depth + '}',
                      json.dumps(dict(valid, users=['bad'])),
                      json.dumps(dict(valid, users={attest.OWNER: 'bad'})),
                      json.dumps(dict(valid, memberships={self.project: ['bad']})))
        for index, contents in enumerate(bad_states):
            with self.subTest(state=index):
                if contents is not None:
                    path.write_text(contents)
                body = json.loads(self.execute(request)['stdout'])
                self.assertIn(body['stale'], ('unknown', 'partial'))
                self.assertIsNone(body['cursor'])
                self.assertEqual('unknown', body['items'][0]['state'])

        path.write_text(json.dumps(valid))
        search = context_find.search

        def remove_authority(*args, **kwargs):
            result = search(*args, **kwargs)
            path.unlink()
            return result

        with mock.patch.object(context_find, 'search', side_effect=remove_authority):
            body = json.loads(self.execute(request)['stdout'])
        self.assertEqual('lagging', body['stale'])
        self.assertEqual('unknown', body['items'][0]['state'])
        self.assertIsNone(body['cursor'])

    def test_host_operator_attestation_remains_current_without_web_state(self):
        import test_decision_attest as attest
        decision = row('pp-3', issue_type='decision')
        journal = attest.Case('runTest')
        journal.journal = self.case.root / 'projects' / self.project
        journal.seq = 0
        journal.attest(decision, attest.OPS[0], project=self.project)
        self.rows.append(decision)
        with mock.patch.object(self.endpoint, 'configured_operators', return_value=attest.OPS):
            body = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
        self.assertEqual('counts', body['items'][0]['state'])
        self.assertEqual('current', body['stale'])
        self.assertIsNotNone(body['cursor'])

    def test_incomplete_projection_stays_partial_when_source_also_changes(self):
        self.rows = [row('pp-1', title='\u3042' * 400 + ' orthogonal'),
                     row('pp-2', issue_type='decision')]
        fresh = [row('pp-1', title='Changed orthogonal'), row('pp-2', issue_type='decision')]
        self.cache.side_effect = [{'rows': self.rows, 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g2'}]
        with mock.patch('read_cache.project_generation', return_value='g2'):
            body = json.loads(self.execute()['stdout'])
        self.assertEqual('partial', body['stale'])
        self.assertTrue(body['total_is_lower_bound'])
        self.assertIsNone(body['cursor'])

    def decision_grant_fixture(self):
        import test_decision_attest as attest
        from http_authority import SCHEMA_VERSION
        path = self.case.root / 'http-state.json'
        snapshot = attest.web_state()
        for field in ('memberships', 'coordinator_grants'):
            snapshot[field][self.project] = snapshot[field].pop(attest.PROJECT)
        snapshot['agents'][attest.AGENT]['projects'] = [self.project]
        snapshot['schema_version'] = SCHEMA_VERSION
        decision = row('pp-3', issue_type='decision')
        journal = attest.Case('runTest')
        journal.journal = self.case.root / 'projects' / self.project
        journal.seq = 0
        journal.attest(decision, attest.AGENT, project=self.project)
        self.rows.append(decision)
        revoked = copy.deepcopy(snapshot)
        revoked['coordinator_grants'][self.project].clear()
        return path, {'counts': snapshot, 'revoked': revoked, 'deleted': None}

    def decision_grant_transition(self, path, before, after):
        def write(snapshot):
            if snapshot is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(json.dumps(snapshot))

        write(before)
        search = context_find.search

        def change_after_search(*args, **kwargs):
            answer = search(*args, **kwargs)
            write(after)
            return answer

        request = self.request(['orthogonal', '--limit', '1', '--json'])
        with mock.patch.object(context_find, 'search', side_effect=change_after_search):
            return json.loads(self.execute(request)['stdout'])

    def test_decision_grant_is_read_again_before_returning_a_cursor(self):
        path, views = self.decision_grant_fixture()
        revoked = 'attester-not-authorised'
        transitions = (('counts', 'revoked', revoked),
                       ('revoked', 'counts', revoked),
                       ('counts', 'deleted', 'unknown'),
                       ('deleted', 'counts', 'unknown'),
                       ('revoked', 'deleted', 'unknown'))
        for before, after, expected in transitions:
            with self.subTest(before=before, after=after):
                checked = self.decision_grant_transition(path, views[before], views[after])
                self.assertEqual('decision', checked['items'][0]['kind'])
                self.assertEqual(expected, checked['items'][0]['state'])
                self.assertEqual('lagging', checked['stale'])
                self.assertIsNone(checked['cursor'])

    def test_partial_find_stays_partial_when_decision_authority_changes(self):
        path, views = self.decision_grant_fixture()
        self.rows[0] = row('pp-1', title='\u3042' * 400, text='')
        checked = self.decision_grant_transition(path, views['counts'], views['revoked'])
        self.assertEqual('decision', checked['items'][0]['kind'])
        self.assertEqual('partial', checked['stale'])
        self.assertTrue(checked['total_is_lower_bound'])
        self.assertIsNone(checked['cursor'])

    def test_authority_recheck_uses_the_fresh_decision_after_source_change(self):
        path, views = self.decision_grant_fixture()
        fresh = copy.deepcopy(self.rows)
        fresh[-1]['description'] = 'Replacement decision text'
        self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g2'}]
        with mock.patch('read_cache.project_generation', return_value='g2'):
            checked = self.decision_grant_transition(path, views['counts'], views['revoked'])
        self.assertEqual('decision', checked['items'][0]['kind'])
        self.assertEqual('attestation-stale', checked['items'][0]['state'])
        self.assertEqual('lagging', checked['stale'])
        self.assertIsNone(checked['cursor'])

    def test_fresh_source_decision_is_used_for_final_authority_recheck(self):
        import decision_attest
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        fresh = copy.deepcopy(self.rows)
        fresh[-1]['comments'] = [item for item in fresh[-1]['comments']
                                 if not item['text'].startswith(decision_attest.PREFIX)]
        self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g2'}]
        with mock.patch('read_cache.project_generation', return_value='g2'):
            answer = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
        self.assertEqual('not-attested', answer['items'][0]['state'])
        self.assertEqual('lagging', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_deleted_fresh_decision_falls_back_to_original_and_lagging(self):
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        fresh = copy.deepcopy(self.rows[:-1])
        self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g2'}]
        with mock.patch('read_cache.project_generation', return_value='g2'):
            answer = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
        self.assertEqual('counts', answer['items'][0]['state'])
        self.assertEqual('lagging', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_unreadable_fresh_decision_preserves_partial_recheck(self):
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        fresh = copy.deepcopy(self.rows)
        fresh[-1]['comments'] = 'unreadable'
        self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g2'}]
        with mock.patch('read_cache.project_generation', return_value='g2'):
            answer = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
        self.assertEqual('counts', answer['items'][0]['state'])
        self.assertEqual('partial', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_duplicate_or_out_of_scope_fresh_decision_is_not_used(self):
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        for mode in ('duplicate', 'out-of-scope'):
            with self.subTest(mode=mode):
                fresh = copy.deepcopy(self.rows)
                if mode == 'duplicate':
                    fresh.append(copy.deepcopy(fresh[-1]))
                else:
                    fresh[-1]['issue_type'] = 'task'
                self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                          {'rows': fresh, 'generation': 'g2'}]
                with mock.patch('read_cache.project_generation', return_value='g2'):
                    answer = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
                self.assertEqual('counts', answer['items'][0]['state'])
                self.assertEqual('partial' if mode == 'duplicate' else 'lagging', answer['stale'])
                self.assertIsNone(answer['cursor'])

    def test_same_generation_does_not_read_or_use_a_fresh_decision_row(self):
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        fresh = copy.deepcopy(self.rows)
        fresh[-1]['comments'] = []
        self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g1'}]
        answer = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
        self.assertEqual('counts', answer['items'][0]['state'])
        self.assertEqual('current', answer['stale'])
        self.assertEqual(1, self.cache.call_count)
        self.assertIsNotNone(answer['cursor'])

    def test_cursor_binds_actor_but_omits_operator_authority(self):
        args = ['orthogonal', '--limit', '1', '--json']
        def page():
            return json.loads(self.execute(self.request(args), key_projects={self.project})['stdout'])
        with mock.patch.object(self.endpoint, 'configured_operators', return_value=['coordinator']):
            first = page()
        with mock.patch.object(self.endpoint, 'configured_operators', return_value=['another-coordinator']):
            second = page()
        self.assertIsNotNone(first['cursor'])
        self.assertEqual(first['cursor'], second['cursor'])
        self.cache.reset_mock()
        with self.assertRaisesRegex(ValueError, 'start the search again'):
            self.execute(self.request(args + ['--cursor', first['cursor']], actor='alice/session2'),
                         key_projects={self.project})
        self.cache.assert_not_called()

    def test_partial_source_recheck_discards_an_initial_cursor_and_marks_lower_bound(self):
        options = ['orthogonal', '--limit', '1', '--json']
        initial = json.loads(self.execute(self.request(options))['stdout'])
        self.assertFalse(initial['total_is_lower_bound'])
        self.assertIsNotNone(initial['cursor'])
        self.cache.side_effect = [{'rows': self.rows, 'generation': 'g1'},
                                  {'rows': self.rows + [row('pp-3')], 'generation': 'g2'}]
        with mock.patch('read_cache.project_generation', return_value='g2'), \
                mock.patch.object(context_find, 'MAX_ROWS', len(self.rows)):
            partial = json.loads(self.execute(self.request(options))['stdout'])
        self.assertEqual('partial', partial['stale'])
        self.assertTrue(partial['total_is_lower_bound'])
        self.assertIsNone(partial['cursor'])

    def test_configured_help_is_json_without_a_native_read(self):
        answer = self.execute(self.request(['--help']))
        self.assertEqual(0, answer['returncode'])
        body = json.loads(answer['stdout'])
        self.assertEqual('cli-contract-v1', body['contract'])
        self.assertEqual('find', body['command'])
        self.assertEqual(5, body['default_limit'])
        self.cache.assert_not_called()
        self.assertEqual([], self.case.tracker.calls)

    def test_find_help_respects_bound_project_scope(self):
        with self.assertRaisesRegex(ValueError, 'project'):
            self.execute(self.request(['--help']), key_projects={'different'})
        self.cache.assert_not_called()

    def test_denied_project_before_native_read_missing_and_existing_identical(self):
        messages = []
        for project in (self.project, 'missing'):
            with self.subTest(project=project), self.assertRaises(ValueError) as refused:
                self.execute(self.request(project=project), key_projects={'different'})
            messages.append(str(refused.exception))
        self.assertEqual(messages[0], messages[1])
        self.cache.assert_not_called()
        self.assertEqual([], self.case.tracker.calls)

    def test_caller_visibility_override_and_operation_identity_refused(self):
        for fields in ({'scope': {'kinds': list(context_find.KINDS)}}, {'operation_id': 'fake-id'},
                       {'documents': self.rows}, {'attachments': {'0': {'text': 'override'}}}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.execute(self.request(**fields))
        self.cache.assert_not_called()
        self.assertEqual([], self.case.tracker.writes)

    def test_final_live_principal_check_cannot_be_skipped(self):
        original = self.endpoint.key_principal_refusal
        calls = []
        def live(request, path, principal):
            calls.append(True)
            if len(calls) >= 3:
                raise ValueError('Key principal no longer owns this actor')
            return original(request, path, principal)
        with mock.patch.object(self.endpoint, 'key_principal_refusal', side_effect=live):
            with self.assertRaisesRegex(ValueError, 'no longer owns'):
                self.execute()
        self.assertGreaterEqual(len(calls), 3)

    def test_live_operator_scope_change_refuses_the_answer(self):
        original = context_find.search
        current = []
        def search(*args, **kwargs):
            answer = original(*args, **kwargs)
            current.append('new-operator')
            return answer
        with mock.patch.object(self.endpoint, 'configured_operators', side_effect=lambda root: list(current)), \
                mock.patch.object(context_find, 'search', side_effect=search):
            with self.assertRaisesRegex(ValueError, 'start the search again'):
                self.execute()

    def test_reader_acceptance_uses_the_same_operator_view_as_bound_scope(self):
        from test_reference_records import ReferenceCase, OPERATOR
        fixture = ReferenceCase('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.propose(statement='orthogonal accepted reference')
        fixture.accept(1, fixture.sha(1))
        self.rows = fixture.native.rows
        observations = []
        def live_operators(root):
            result = [OPERATOR] if not observations else []
            observations.append(result)
            return result
        with mock.patch.object(self.endpoint, 'configured_operators', side_effect=live_operators):
            try:
                result = self.execute(self.request(['orthogonal', '--kind', 'ref', '--json']))
            except ValueError as error:
                self.assertIn('start the search again', str(error))
                return
        answer = json.loads(result['stdout'])
        self.assertEqual(1, answer['total'])
        self.assertEqual('draft', answer['items'][0]['trust_class'])

    def test_unknown_generation_has_no_cursor(self):
        path, views = self.decision_grant_fixture()
        self.snapshot.stop()
        with mock.patch('read_cache.cached_export_snapshot',
                        return_value={'rows': self.rows, 'generation': None}), \
                mock.patch('read_cache.project_generation', return_value=None):
            answer = self.decision_grant_transition(path, views['counts'], views['revoked'])
        self.assertEqual('attester-not-authorised', answer['items'][0]['state'])
        self.assertEqual('unknown', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_native_source_failure_cannot_become_a_current_empty_answer(self):
        self.cache.side_effect = ValueError('Native snapshot unavailable')
        with self.assertRaisesRegex(ValueError, 'Native snapshot unavailable'):
            self.execute()
        self.assertEqual([], self.case.tracker.writes)

    def test_visible_write_during_search_is_lagging_and_cannot_paginate(self):
        calls = []
        def snapshot(*args, **kwargs):
            calls.append(True)
            data = copy.deepcopy(self.rows)
            if len(calls) > 1:
                data[0]['description'] += ' changed'
            return {'rows': data, 'generation': 'g1' if len(calls) == 1 else 'g2'}
        with mock.patch('read_cache.cached_export_snapshot', side_effect=snapshot), \
                mock.patch('read_cache.project_generation', return_value='g2'):
            body = json.loads(self.execute(self.request(['orthogonal', '--limit', '1', '--json']))['stdout'])
        self.assertEqual('lagging', body['stale'])
        self.assertIsNone(body['cursor'])

    def test_hidden_machine_write_does_not_change_visible_generation_or_page(self):
        before = json.loads(self.execute()['stdout'])
        calls = []
        def snapshot(*args, **kwargs):
            calls.append(True)
            data = copy.deepcopy(self.rows)
            if len(calls) > 1:
                data.append(row('pp-event', text='orthogonal hidden event', issue_type='event'))
            return {'rows': data, 'generation': 'g1' if len(calls) == 1 else 'g2'}
        with mock.patch('read_cache.cached_export_snapshot', side_effect=snapshot), \
                mock.patch('read_cache.project_generation', return_value='g2'):
            after = json.loads(self.execute()['stdout'])
        for field in ('total', 'items', 'coverage', 'stale', 'cursor'):
            self.assertEqual(before[field], after[field], field)
        self.assertEqual(before['watermark']['generation'], after['watermark']['generation'])

    def test_http_descriptor_has_no_search_surface_and_no_native_read(self):
        # Even a server launch with the private authority config has no find route.
        with self.assertRaises(ValueError):
            self.execute(authority_config=self.case.config)
        self.cache.assert_not_called()
        self.assertEqual([], self.case.tracker.writes)

    def test_read_classification_is_shared_and_has_no_identity_reservation(self):
        request = self.request()
        self.assertTrue(self.endpoint.coordination_lock_shared(request))
        self.assertFalse(self.endpoint.coordination_lock_shared(dict(request, operation_id='not-a-read')))


class ClientFindTests(unittest.TestCase):
    def test_copied_client_has_find_help_without_application_modules(self):
        with tempfile.TemporaryDirectory() as root:
            copied = Path(root) / 'client.py'
            shutil.copyfile(ROOT / 'client.py', copied)
            answer = subprocess.run([sys.executable, '-I', str(copied), 'find', '--help'],
                                    cwd=root, text=True, capture_output=True, timeout=15)
        self.assertEqual(0, answer.returncode, answer.stderr)
        for option in ('--author', '--task-prefix', '--cursor', '--item-kind'):
            self.assertIn(option, answer.stdout)

    @unittest.skipUnless(os.name == 'posix', 'Local endpoint transport requires POSIX paths')
    def test_copied_client_local_transport_keeps_find_arguments_literal(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            copied, endpoint = root / 'client.py', root / 'endpoint.py'
            shutil.copyfile(ROOT / 'client.py', copied)
            endpoint.write_text('import json,sys\np=json.load(sys.stdin)\n'
                                'print(json.dumps(dict(returncode=0,stdout=json.dumps(p),stderr="")))\n')
            config = root / 'config.json'
            config.write_text(json.dumps(dict(transport='local', python=sys.executable,
                                              endpoint=str(endpoint), root=str(root))))
            local_file = root / 'private.txt'
            local_file.write_text('This stays local and is never attached.')
            args = ['orthogonal', '--file', str(local_file)]
            answer = subprocess.run([sys.executable, '-I', str(copied), '--config', str(config),
                                     '--project', 'sample', '--actor', ACTOR, '--', 'find', *args],
                                    cwd=root, text=True, capture_output=True, timeout=15)
        self.assertEqual(0, answer.returncode, answer.stderr)
        payload = json.loads(answer.stdout)
        self.assertEqual('find', payload['action'])
        self.assertEqual(args, payload['args'])
        self.assertEqual({}, payload['attachments'])

    def test_find_does_not_open_a_local_file_from_an_unsupported_option(self):
        import client
        arguments = ['orthogonal', '--file', '/not-a-file-that-find-may-read']
        with mock.patch.object(Path, 'read_text', side_effect=AssertionError('find opened a file')):
            payload = json.loads(client._wire('sample', ACTOR, arguments, 'find', None))
        self.assertEqual(arguments, payload['args'])
        self.assertEqual({}, payload['attachments'])

    def test_dispatch_and_help_remain_self_contained(self):
        import client
        self.assertIn('find', client.CLIENT_ACTIONS)
        for phrase in ('--author', '--since', '--until', '--task-prefix', '--item-kind', '--cursor'):
            self.assertIn(phrase, client.contributor_command_help('find'))
        self.assertIn('find', client.contributor_command_names())


# kittrial-5bb.746: a search that ends past its budget must not leave that budget
# live in the rows it hands back, and the summary gets its own cutoffs list.
import time

import decision_attest
from test_context_find import comment, search as find_search

try:
    import endpoint as _endpoint_module
except ModuleNotFoundError as _error:  # pragma: no cover - endpoint imports fcntl (POSIX-only)
    # Skip only for a missing fcntl, or for a run that says so itself by blocking endpoint with
    # sys.modules['endpoint'] = None (a failed import never leaves that None behind). Any other
    # import fault is raised: skipping it would hide a broken endpoint (kittrial-gd13).
    if _error.name != 'fcntl' and not (
            _error.name == 'endpoint' and sys.modules.get('endpoint', _error) is None):
        raise
    _endpoint_module = None


class SearchBudgetLifetimeTests(unittest.TestCase):
    """search() itself, no endpoint: runs on every platform."""

    def test_rows_handed_back_no_longer_charge_the_search_budget(self):
        now, seen = [0.0], {}

        def decision(prepared):
            seen['row'] = prepared
            return {'attestation': 'not-attested', 'title': prepared.get('title'),
                    'description': prepared.get('description')}

        rows = [row('pp-1', issue_type='decision', comments=[comment('A plain note')])]
        answer = find_search(rows, decision_reader=decision, clock=lambda: now[0], deadline=1.0)
        self.assertEqual(['task:pp-1'], [item['pointer'] for item in answer['items']])
        self.assertEqual([], answer['coverage']['cutoffs'])
        prepared = seen['row']['comments']
        self.assertEqual(1, len(prepared))
        now[0] = 5.0  # the deadline has passed since search() returned
        try:
            texts = [item['text'] for item in prepared]
        except (Exception, context_find._Stop) as error:
            self.fail('reading a returned comment list raised %s: %s' % (type(error).__name__, error))
        self.assertEqual(['A plain note'], texts)
        self.assertEqual([], answer['coverage']['cutoffs'])

    def test_summary_cutoffs_is_a_new_list(self):
        seen = {}

        def decision(prepared):
            seen['row'] = prepared
            return {'attestation': 'not-attested', 'title': prepared.get('title'),
                    'description': prepared.get('description')}

        rows = [row('pp-1', issue_type='decision', comments=[comment('A plain note')])]
        answer = find_search(rows, decision_reader=decision)
        own = seen['row']['comments'].budget.coverage
        self.assertIsNot(own, answer['coverage'])
        self.assertIsInstance(own['cutoffs'], set)
        self.assertIsInstance(answer['coverage']['cutoffs'], list)


@unittest.skipIf(_endpoint_module is None, 'endpoint imports fcntl (POSIX-only)')
class DeadlineRecheckTests(unittest.TestCase):
    """find_read re-reads stamped decisions after search() returns, past its deadline."""

    setUp = EndpointFindTests.setUp
    request = EndpointFindTests.request
    execute = EndpointFindTests.execute
    decision_grant_fixture = EndpointFindTests.decision_grant_fixture
    BUDGET = 0.25

    def find(self, request=None, **kwargs):
        """The find answer: rc 0 and valid JSON, or a failure (never an error)."""
        try:
            answer = self.execute(request, **kwargs)
        except (Exception, context_find._Stop) as error:
            self.fail('find raised %s: %s' % (type(error).__name__, error))
        self.assertEqual(0, answer['returncode'], answer)
        try:
            return json.loads(answer['stdout'])
        except ValueError:
            self.fail('find output is not JSON: %r' % answer['stdout'][:200])

    def past_deadline(self, after_call=1):
        """Wrap search so that, after call ``after_call``, it returns past its deadline."""
        search, calls = context_find.search, []

        def wrapped(*args, **kwargs):
            answer = search(*args, **kwargs)
            calls.append(answer)
            if len(calls) == after_call:
                while time.monotonic() <= kwargs['deadline']:
                    time.sleep(0.01)
            return answer

        patches = (mock.patch.object(context_find, 'COMPUTE_SECONDS', self.BUDGET),
                   mock.patch.object(context_find, 'search', side_effect=wrapped))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return calls

    def commented_decision(self):
        self.rows.append(row('pp-3', issue_type='decision', comments=[comment('A plain note on this decision')]))

    def assert_decision_answered(self, body, calls, state='not-attested'):
        self.assertTrue(calls, 'search was not called')
        for answer in calls:
            self.assertNotIn('computation-time', answer['coverage']['cutoffs'], 'the fixture search itself ran out')
        decision = [item for item in body['items'] if item['kind'] == 'decision']
        self.assertEqual(['task:pp-3'], [item['pointer'] for item in decision])
        self.assertEqual(state, decision[0]['state'])

    def test_decision_recheck_after_deadline_answers(self):
        self.commented_decision()
        calls = self.past_deadline()
        body = self.find()
        self.assert_decision_answered(body, calls)
        self.assertEqual('current', body['stale'])

    def test_confined_decision_recheck_after_deadline_answers(self):
        self.commented_decision()
        calls = self.past_deadline()
        body = self.find(key_projects={self.project})
        self.assert_decision_answered(body, calls)
        self.assertEqual('current', body['stale'])

    def test_fresh_decision_recheck_after_deadline_answers(self):
        # Stale generation: the recheck reads the decision rows of the second search.
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        fresh = copy.deepcopy(self.rows)
        fresh[-1]['description'] = 'Replacement decision text'
        self.cache.side_effect = [{'rows': copy.deepcopy(self.rows), 'generation': 'g1'},
                                  {'rows': fresh, 'generation': 'g2'}]
        calls = self.past_deadline(after_call=2)
        with mock.patch('read_cache.project_generation', return_value='g2'):
            body = self.find(self.request(['orthogonal', '--json']))
        self.assertEqual(2, len(calls))
        self.assert_decision_answered(body, calls, state='attestation-stale')
        self.assertEqual('lagging', body['stale'])
        self.assertIsNone(body['cursor'])

    def test_damaged_web_authority_member_still_reads_unknown(self):
        # What the narrowed except still catches: a fault raised while reading web authority.
        import test_decision_attest as attest
        path, views = self.decision_grant_fixture()
        damaged = copy.deepcopy(views['counts'])
        damaged['agents'][attest.AGENT]['projects'] = 5
        path.write_text(json.dumps(damaged))
        body = self.find(self.request(['orthogonal', '--json']))
        decision = [item for item in body['items'] if item['kind'] == 'decision']
        self.assertEqual(['unknown'], [item['state'] for item in decision])
        self.assertEqual('unknown', body['stale'])

    def test_damaged_web_authority_one_frame_deeper_still_reads_unknown(self):
        # kittrial-gd13 (A-K746-03): the fault is in http_authority.grant_issuer_holds, which
        # decision_attest.authority calls, so the innermost frame alone does not show it.
        # authority_state() refuses a role that is not text, so the state is damaged after that check.
        import test_decision_attest as attest
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        read_answer, innermost = decision_attest.read_answer, []

        def read_damaged(row, project, state, *args, **kwargs):
            if state is not None:
                state = copy.deepcopy(state)
                state['memberships'][project][attest.OWNER] = ['owner']  # the issuer of the grant
            try:
                return read_answer(row, project, state, *args, **kwargs)
            except TypeError as error:
                innermost.append(traceback.extract_tb(error.__traceback__)[-1].name)
                raise

        with mock.patch.object(decision_attest, 'read_answer', side_effect=read_damaged):
            body = self.find(self.request(['orthogonal', '--json']))
        self.assertEqual({'grant_issuer_holds'}, set(innermost))
        decision = [item for item in body['items'] if item['kind'] == 'decision']
        self.assertEqual(['unknown'], [item['state'] for item in decision])
        self.assertEqual('unknown', body['stale'])

    def test_damaged_web_authority_behind_a_wrapper_still_reads_unknown(self):
        # kittrial-gd13 (A-K746-01): authority behind a wrapper that has no __code__ of its own.
        import test_decision_attest as attest
        path, views = self.decision_grant_fixture()
        damaged = copy.deepcopy(views['counts'])
        damaged['agents'][attest.AGENT]['projects'] = 5
        path.write_text(json.dumps(damaged))
        with mock.patch.object(decision_attest, 'authority', _CallableWrapper(decision_attest.authority)):
            body = self.find(self.request(['orthogonal', '--json']))
        decision = [item for item in body['items'] if item['kind'] == 'decision']
        self.assertEqual(['unknown'], [item['state'] for item in decision])
        self.assertEqual('unknown', body['stale'])

    def test_decision_row_fault_is_not_retried_as_unknown_authority(self):
        # A fault outside the authority check (here, once, while reading the row's
        # comments) must surface, not become a read with no authority state.
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        reading, calls = decision_attest.reading, []

        def flaky(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise AttributeError("'list' object has no attribute 'add'")
            return reading(*args, **kwargs)

        with mock.patch.object(decision_attest, 'reading', side_effect=flaky):
            with self.assertRaises(AttributeError):
                self.execute(self.request(['orthogonal', '--json']))
        self.assertEqual(1, len(calls))

    def assert_row_fault_surfaces(self, wrap):
        """A fault in ``reading``, behind the decorator ``authority`` has too, is raised by the first read."""
        path, views = self.decision_grant_fixture()
        path.write_text(json.dumps(views['counts']))
        reading, calls = decision_attest.reading, []

        def flaky(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise AttributeError('a fault of the row')
            return reading(*args, **kwargs)

        with mock.patch.object(decision_attest, 'reading', _decorated(flaky)), \
                mock.patch.object(decision_attest, 'authority', wrap(decision_attest.authority)):
            with self.assertRaisesRegex(AttributeError, '^a fault of the row$'):
                self.execute(self.request(['orthogonal', '--json']))
        self.assertEqual(1, len(calls))

    def test_decision_row_fault_behind_the_decorator_of_authority_surfaces(self):
        # The wrappers of one decorator share one code object: a frame of it says nothing of which function ran.
        self.assert_row_fault_surfaces(_decorated)

    def test_decision_row_fault_behind_the_decorator_of_a_wrapped_authority_surfaces(self):
        self.assert_row_fault_surfaces(lambda function: _CallableWrapper(_decorated(function)))

    def assert_damaged_authority_reads_unknown(self, wrap):
        import test_decision_attest as attest
        path, views = self.decision_grant_fixture()
        damaged = copy.deepcopy(views['counts'])
        damaged['agents'][attest.AGENT]['projects'] = 5
        path.write_text(json.dumps(damaged))
        with mock.patch.object(decision_attest, 'reading', _decorated(decision_attest.reading)), \
                mock.patch.object(decision_attest, 'authority', wrap(decision_attest.authority)):
            body = self.find(self.request(['orthogonal', '--json']))
        decision = [item for item in body['items'] if item['kind'] == 'decision']
        self.assertEqual(['unknown'], [item['state'] for item in decision])
        self.assertEqual('unknown', body['stale'])

    def test_damaged_web_authority_behind_a_shared_decorator_still_reads_unknown(self):
        self.assert_damaged_authority_reads_unknown(_decorated)

    def test_damaged_web_authority_behind_a_wrapped_shared_decorator_still_reads_unknown(self):
        self.assert_damaged_authority_reads_unknown(lambda function: _CallableWrapper(_decorated(function)))


# kittrial-gd13: which callables _raised_within sees through, and when this module may skip.
import functools
import traceback


class _CallableWrapper:
    """A wrapper with ``__wrapped__`` and no ``__code__``, as functools.lru_cache gives."""

    def __init__(self, function):
        functools.update_wrapper(self, function)

    def __call__(self, *args, **kwargs):
        return self.__wrapped__(*args, **kwargs)


def _decorated(function):
    """An ordinary decorator: each function it wraps gets a wrapper with the same ``__code__``."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        return function(*args, **kwargs)
    return wrapper


class _Unbounded(BaseException):
    """A chain was followed far past its bound. Not an Exception, so that no guard hides it."""


@unittest.skipIf(_endpoint_module is None, 'endpoint imports fcntl (POSIX-only)')
class RaisedWithinWrapperTests(unittest.TestCase):

    def raised_within(self, function):
        """The answer for a fault raised by calling ``function``; an error of its own is a failure."""
        try:
            function()
        except TypeError as error:
            fault = error
        try:
            return _endpoint_module._raised_within(fault, function)
        except (Exception, _Unbounded) as error:
            self.fail('_raised_within raised %s: %s' % (type(error).__name__, error))

    def test_the_wrapped_chain_is_followed_and_nothing_else(self):
        def fault():
            raise TypeError('damaged')

        @functools.wraps(fault)
        def faults_itself():
            raise TypeError('damaged in the wrapper')

        def looped():
            raise TypeError('damaged')

        reads = []

        def read():
            reads.append(True)
            if len(reads) > 10000:  # a walk with no bound fails here; it does not hang
                raise _Unbounded('the chain is followed without a bound')

        class Endless:
            # Answers every name, __wrapped__ too, with another of its kind.

            def __getattr__(self, name):
                read()
                return Endless()

            def __call__(self):
                fault()

        class Loop:
            def __call__(self):
                looped()

            @property
            def __wrapped__(self):
                read()
                return looped

        loop = Loop()
        looped.__wrapped__ = loop
        # No __wrapped__, so no way to say what they stand for: the fault surfaces, it is not read as 'unknown'.
        cases = (('plain function', fault, True),
                 ('lru_cache', functools.lru_cache(maxsize=None)(fault), True),
                 ('callable object', _CallableWrapper(fault), True),
                 ('two wrappers', _CallableWrapper(functools.lru_cache(maxsize=None)(fault)), True),
                 ('a wrapper that faults itself', _CallableWrapper(faults_itself), False),
                 ('a loop of __wrapped__', loop, False),
                 ('a chain with no end', Endless(), False),
                 ('partial', functools.partial(fault), False),
                 ('mock', mock.Mock(side_effect=fault), False))
        self.assertEqual({label: expected for label, _function, expected in cases},
                         {label: self.raised_within(function) for label, function, _expected in cases})

    def test_a_chain_of_100_links_is_followed_and_a_longer_one_is_not(self):
        def fault():
            raise TypeError('damaged')

        def chain(links):
            function = fault
            for _link in range(links):
                function = _CallableWrapper(function)
            return function

        self.assertEqual({99: True, 100: True, 101: False, 150: False},
                         {links: self.raised_within(chain(links)) for links in (99, 100, 101, 150)})

    def test_an_attribute_that_raises_gives_false_and_does_not_hide_the_fault(self):
        def fault():
            raise TypeError('damaged')

        def bad(attribute, raised):
            def read(self):
                raise raised('broken descriptor')
            members = {'__call__': lambda self: fault(), '__code__': fault.__code__, attribute: property(read)}
            return type('Bad', (), members)()

        for attribute in ('__wrapped__', '__code__'):
            for raised in (RuntimeError, TypeError, ValueError):
                for wrap in (lambda function: function, _CallableWrapper):
                    function = wrap(bad(attribute, raised))
                    with self.subTest(attribute=attribute, raised=raised.__name__, function=type(function).__name__):
                        self.assertIs(False, self.raised_within(function))


#: Run in a child: import the module with ``endpoint`` or ``fcntl`` blocked, or with an ``endpoint``
#: that is the given source, and run the classes that need it.
_GUARD_PROBE = '''
import importlib.util, json, sys, unittest
kind, value = sys.argv[1:3]
sys.path[:0] = sys.argv[3:]


class Broken:
    def find_spec(self, name, path=None, target=None):
        return importlib.util.spec_from_loader(name, self) if name == 'endpoint' else None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(value, module.__dict__)


if kind == 'block':
    sys.modules[value] = None
elif kind == 'source':
    sys.meta_path.insert(0, Broken())
suite = unittest.defaultTestLoader.loadTestsFromNames(
    ['test_context_find_endpoint.' + name for name in
     ('EndpointFindTests', 'DeadlineRecheckTests', 'RaisedWithinWrapperTests')])
result = unittest.TestResult()
suite.run(result)
print(json.dumps({'ran': result.testsRun, 'skipped': [reason for _test, reason in result.skipped],
                  'failures': [text for _test, text in result.failures],
                  'errors': [text for _test, text in result.errors]}))
'''


@unittest.skipUnless(os.name == 'posix', 'canonical endpoint is a POSIX server')
class EndpointImportGuardTests(unittest.TestCase):
    """The classes that need endpoint skip where fcntl is missing, and nowhere else (kittrial-gd13, A-K746-02)."""

    def probe(self, kind, value=''):
        answer = subprocess.run([sys.executable, '-c', _GUARD_PROBE, kind, value, str(ROOT), str(ROOT / 'tests')],
                                cwd=str(ROOT), text=True, capture_output=True, timeout=120)
        self.assertEqual(0, answer.returncode, answer.stderr)
        return json.loads(answer.stdout.splitlines()[-1])

    def test_without_fcntl_every_test_skips_and_with_it_every_test_runs(self):
        count = sum(unittest.defaultTestLoader.loadTestsFromTestCase(case).countTestCases()
                    for case in (EndpointFindTests, DeadlineRecheckTests, RaisedWithinWrapperTests))
        for blocked in ('fcntl', 'endpoint'):
            with self.subTest(blocked=blocked):
                result = self.probe('block', blocked)
                self.assertEqual((0, 0), (len(result['errors']), len(result['failures'])),
                                 (result['errors'] + result['failures'])[:1])
                self.assertEqual(['endpoint imports fcntl (POSIX-only)'] * count, result['skipped'])
        with self.subTest(blocked=None):
            result = self.probe('none')  # a failure in it is this module's own to report
            self.assertEqual((count, []), (result['ran'], result['skipped']))

    def test_any_other_import_fault_of_endpoint_fails_the_run(self):
        for source, said in (
                ('import kgd13_no_such_module', "No module named 'kgd13_no_such_module'"),
                ('from record_json import kgd13_no_such_name', "cannot import name 'kgd13_no_such_name'"),
                ('from fcntl import kgd13_no_such_name', "cannot import name 'kgd13_no_such_name'"),
                ('raise ModuleNotFoundError("No module named \'endpoint\'", name="endpoint")',
                 "No module named 'endpoint'")):
            with self.subTest(source=source):
                result = self.probe('source', source)
                self.assertEqual([], result['skipped'])
                self.assertTrue(result['errors'], result)
                self.assertIn(said, result['errors'][0])

    def test_a_blocked_endpoint_excuses_only_its_own_missing_module(self):
        # The None is there, and the module that is missing is another one: the fault is raised. One import
        # in the child, not probe(): unittest's loader tries again, and then the None does block endpoint.
        source = (
            "import sys\n"
            "class Finder:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'endpoint':\n"
            "            sys.modules['endpoint'] = None\n"
            "            raise ModuleNotFoundError('another module', name='kgd13_other')\n"
            "sys.path[:0] = sys.argv[1:]\n"
            "sys.meta_path.insert(0, Finder())\n"
            "try:\n"
            "    import test_context_find_endpoint\n"
            "except ModuleNotFoundError as error:\n"
            "    print('raised', error.name)\n"
            "else:\n"
            "    print('taken as a skip')\n")
        answer = subprocess.run([sys.executable, '-c', source, str(ROOT), str(ROOT / 'tests')],
                                cwd=str(ROOT), text=True, capture_output=True, timeout=120)
        self.assertEqual((0, 'raised kgd13_other'), (answer.returncode, answer.stdout.strip()), answer.stderr)


if __name__ == '__main__':
    unittest.main()
