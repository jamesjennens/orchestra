"""Sign-in warnings over a disposable loopback HTTP service."""
import contextlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import http_auth
import http_client
import http_service
from test_http_agents import AgentHarness, Response

DAY = 86400
KEY_ENDS = 'orchestra-key-ends'
ME = '/v1/agents/me'


class AgentSignInWarning(AgentHarness):
    def setUp(self):
        super().setUp()
        self.now = self.store.now()
        self.store.clock = lambda: self.now
        self.owner = self.admin_token()
        self.agent, self.key, made = self.agent_secret(self.owner, scopes=['read'])
        self.credential = made['credential']['id']

    def deadline(self, credential, days):
        end = self.now + days * DAY
        self.store.state['credentials'][credential].update(expires_at=end, agent_raw_expires_at=end)
        return http_auth.now_iso(end)

    def issue_second_key(self):
        issued = self.request('POST', '/v1/agents/%s/credentials' % self.agent, {}, token=self.owner)
        self.assertEqual(201, issued.status, issued.data)
        return issued.data['credential']

    def test_next_and_wait_warn_for_the_calling_key_only(self):
        second = self.issue_second_key()
        first_end = self.deadline(self.credential, 14)
        second_end = self.deadline(second['id'], 3)
        for token, credential, end, level in ((self.key, self.credential, first_end, 'warning'),
                                               (second['secret'], second['id'], second_end, 'urgent')):
            me = self.request('GET', ME, token=token)
            for path in (ME, ME + '/next', ME + '/wait', '/v1/sessions/current'):
                with self.subTest(path=path, level=level):
                    answer = self.request('GET', path, token=token)
                    self.assertEqual(200, answer.status, answer.data)
                    self.assertEqual(end + '; level=' + level, answer.headers[KEY_ENDS])
                    self.assertEqual(me.data['credential_expiry'], answer.data['credential_expiry'])
                    self.assertEqual(credential, answer.data['credential_expiry']['id'])

    def test_earlier_raw_deadline_sets_the_warning_level_and_displayed_date(self):
        self.deadline(self.credential, 20)
        record = self.store.state['credentials'][self.credential]
        record['agent_raw_expires_at'] = self.now + 2 * DAY
        end = http_auth.now_iso(record['agent_raw_expires_at'])
        for path in (ME + '/next', ME + '/wait'):
            with self.subTest(path=path):
                answer = self.request('GET', path, token=self.key)
                self.assertEqual(200, answer.status, answer.data)
                self.assertEqual(end + '; level=urgent', answer.headers.get(KEY_ENDS))
                self.assertEqual(end, answer.data['credential_expiry']['expires_at'])
                self.assertEqual('urgent', answer.data['credential_expiry']['expiry_warning'])
        work = self.request('GET', '/v1/me/work', token=self.owner)
        self.assertEqual(200, work.status, work.data)
        warning, = work.data['agent_credential_warnings']
        self.assertEqual((end, 'urgent'), (warning['expires_at'], warning['expiry_warning']))

    def damage_policy(self):
        with self.store.lock:
            self.store.state['agent_credential_policy'] = {'schema_version': 1}

    def test_damaged_policy_keeps_agent_and_owner_reads(self):
        project = self.create_project(self.owner, 'Project credentials')
        aid, _, _ = self.agent_secret(self.owner, name='Project agent', projects=[project])
        self.deadline(self.credential, 2)
        self.damage_policy()
        for path, token in (('/v1/sessions/current', self.key), (ME, self.key),
                            (ME + '/next', self.key), (ME + '/wait', self.key),
                            ('/v1/me/work', self.owner), ('/v1/agents', self.owner),
                            ('/v1/agents?limit=10', self.owner),
                            (f'/v1/projects/{project}/agents/{aid}', self.owner)):
            with self.subTest(path=path):
                answer = self.request('GET', path, token=token)
                self.assertEqual(200, answer.status, answer.data)
                self.assertNotIn(KEY_ENDS, answer.headers)
                self.assertIsNone(answer.data.get('credential_expiry'))
                if path == '/v1/me/work':
                    self.assertEqual([], answer.data.get('agent_credential_warnings'))
                    self.assertIn(self.agent, [a['id'] for a in answer.data['agents']])
                if '?' in path:
                    self.assertIn('extend_all_expiring', answer.data)
                    self.assertIsNone(answer.data['extend_all_expiring'])
                    self.assertNotIn('credential_warnings_off', answer.data)
        for method, body in (('GET', None), ('PATCH', {'agent_credential_days': 2, 'reason': 'Shorter'})):
            reply = self.request(method, '/v1/admin/agent-credential-policy', body, token=self.owner)
            self.assertGreaterEqual(reply.status, 400)
        self.assertEqual({'schema_version': 1}, self.service.state['agent_credential_policy'])

    def test_warning_log_only_on_failure_and_recovery(self):
        self.deadline(self.credential, 2)
        self.damage_policy()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            for path, token in (('/v1/projects', self.key), ('/v1/projects', self.owner),
                                ('/v1/agents/' + self.agent, self.owner), ('/v1/projects', self.key)):
                self.request('GET', path, token=token)
            self.assertEqual(['Agent sign-in warnings unavailable.'], log.getvalue().splitlines())
            with self.store.lock:
                del self.store.state['agent_credential_policy']
            for _ in range(2):
                self.assertIn(KEY_ENDS, self.request('GET', ME, token=self.key).headers)
        self.assertEqual(['Agent sign-in warnings unavailable.', 'Agent sign-in warnings restored.'],
                         log.getvalue().splitlines())

    def test_damaged_policy_preserves_key_status(self):
        held, gone = self.issue_second_key()['id'], self.issue_second_key()['id']
        records = self.store.state['credentials']
        records[held]['suspended'] = {'reason': 'Review'}
        records[gone]['revoked'] = True
        self.deadline(self.credential, 2)
        self.damage_policy()
        for path, token in (('/v1/agents/' + self.agent, self.owner), (ME, self.key)):
            with self.subTest(path=path):
                answer = self.request('GET', path, token=token)
                self.assertEqual(200, answer.status, answer.data)
                agent = answer.data.get('agent', answer.data)
                rows = {row['id']: row for row in agent['credentials']}
                for key in (held, gone, self.credential):
                    row = rows[key]
                    self.assertIs(key == self.credential, row.get('working'))
                    self.assertIs(key == gone, row.get('revoked'))
                    self.assertIs(key == held, bool(row.get('suspended')))
                    self.assertIs(False, row.get('expires_soon'))
                    self.assertIsNone(row.get('expiry_warning'))

    def test_inactive_keys_show_the_earlier_deadline(self):
        record = self.store.state['credentials'][self.credential]
        for field, value, days in (('suspended', {'reason': 'Review'}, 2), ('revoked', True, 1),
                                   ('revoked', False, -1)):
            with self.subTest(field=field, days=days):
                record.pop('suspended', None)
                record[field] = value
                record.update(expires_at=self.now + 20 * DAY, agent_raw_expires_at=self.now + days * DAY)
                answer = self.request('GET', '/v1/agents/' + self.agent, token=self.owner)
                self.assertEqual(200, answer.status, answer.data)
                row, = answer.data['credentials']
                self.assertFalse(row['working'])
                self.assertEqual(http_auth.now_iso(self.now + days * DAY), row['expires_at'])

    def test_invalid_sibling_deadlines_are_null(self):
        sibling = self.store.state['credentials'][self.issue_second_key()['id']]
        sibling['revoked'] = True
        for field, bad in (('expires_at', 'broken'), ('agent_raw_expires_at', False),
                           ('agent_raw_expires_at', None), ('expires_at', None)):
            sibling.update(expires_at=self.now + DAY, agent_raw_expires_at=self.now + DAY)
            sibling[field] = bad
            for path, token in ((ME, self.key), (ME + '/next', self.key), ('/v1/agents/' + self.agent, self.owner)):
                with self.subTest(field=field, value=bad, path=path):
                    answer = self.request('GET', path, token=token)
                    self.assertEqual(200, answer.status, answer.data)
                    rows = answer.data.get('agent', answer.data)['credentials']
                    row = next(row for row in rows if row['id'] == sibling['id'])
                    self.assertIn('expires_at', row)
                    self.assertIsNone(row['expires_at'])
                    self.assertFalse(row['working'])

    def test_unprintable_legacy_deadline_does_not_change_liveness(self):
        record = self.store.state['credentials'][self.credential]
        for field in ('agent_written_raw', 'agent_issued_raw', 'issued_raw', 'agent_raw_expires_at'):
            record.pop(field, None)
        record['expires_at'] = 1e20
        for path in (ME, ME + '/next', ME + '/wait', '/v1/sessions/current'):
            with self.subTest(path=path):
                reply = self.request('GET', path, token=self.key)
                self.assertEqual(200, reply.status, reply.data)
                self.assertNotIn(KEY_ENDS, reply.headers)
                expiry = reply.data.get('credential_expiry')
                self.assertIsInstance(expiry, dict)
                self.assertTrue(expiry['working'])
                self.assertIsNone(expiry['expires_at'])

    def test_my_work_omits_agents_of_disabled_owners(self):
        owner = self.create_account(self.owner, 'warning-owner', 'warning-owner-password-1')
        session = self.login('warning-owner', 'warning-owner-password-1')[0]
        aid, _, made = self.agent_secret(session, name='Agent of another owner', scopes=['read'])
        self.deadline(made['credential']['id'], 2)
        work = self.request('GET', '/v1/me/work', token=self.owner)
        self.assertEqual(200, work.status, work.data)
        self.assertEqual([aid], [row['agent_id'] for row in work.data['agent_credential_warnings']])
        self.store.state['users'][owner]['disabled'] = True
        work = self.request('GET', '/v1/me/work', token=self.owner)
        self.assertEqual(200, work.status, work.data)
        self.assertEqual([], work.data['agent_credential_warnings'])

    def test_write_replay_reads_the_current_deadline_and_level(self):
        expected = self.deadline(self.credential, 3)
        payload = {'working_directory': '/synthetic/work'}
        first = self.request('PATCH', ME, payload, token=self.key, key='sign-in-replay')
        self.assertEqual(200, first.status, first.data)
        self.assertEqual(expected + '; level=urgent', first.headers[KEY_ENDS])
        expected = self.deadline(self.credential, 10)
        replay = self.request('PATCH', ME, payload, token=self.key, key='sign-in-replay')
        self.assertEqual(200, replay.status, replay.data)
        self.assertEqual(first.data, replay.data)
        self.assertEqual(expected + '; level=warning', replay.headers[KEY_ENDS])
        self.deadline(self.credential, 15)
        replay = self.request('PATCH', ME, payload, token=self.key, key='sign-in-replay')
        self.assertEqual(200, replay.status, replay.data)
        self.assertEqual(first.data, replay.data)
        self.assertNotIn(KEY_ENDS, replay.headers)

    def claim_fixture(self):
        project = self.create_project(self.owner, 'Warning recovery')
        agent, secret, _ = self.agent_secret(self.owner, name='Claiming agent', projects=[project])
        task = self.create_task(self.owner, project, 'Claim despite warning failure')
        self.assertEqual(201, task.status, task.data)
        path = '/v1/projects/%s/tasks/%s/claim' % (project, task.data['id'])
        return agent, secret, path

    def test_unreadable_running_policy_leaves_claim_replay_and_reads_whole(self):
        agent, secret, path = self.claim_fixture()
        with self.store.lock:
            self.store.state['agent_credential_policy'] = {'schema_version': 1}
            self.store.save()
        with self.assertRaises(ValueError):
            self.service.agent_credential_policy()
        first = self.request('POST', path, {}, token=secret, key='claim-unreadable-policy')
        replay = self.request('POST', path, {}, token=secret, key='claim-unreadable-policy')
        read = self.request('GET', '/v1/projects', token=secret)
        for answer in (first, replay, read):
            self.assertEqual(200, answer.status, answer.body)
            self.assertNotIn(KEY_ENDS, answer.headers)
            self.assertIsNotNone(answer.data)
        self.assertEqual(agent, first.data['assignee'])
        self.assertEqual(first.data, replay.data)

    def test_one_failed_warning_leaves_one_answer_for_claim_replay_and_read(self):
        agent, secret, path = self.claim_fixture()
        original = http_service.ApiHandler._credential_expiry_view

        def request(method, route, body=None, key=None):
            with mock.patch.object(http_service.ApiHandler, '_credential_expiry_view', autospec=True) as view:
                # Subsequent calls work, so an accidental second response can reach the socket.
                def first_fails(*args, **kwargs):
                    if view.call_count == 1:
                        raise ValueError('temporary policy read failure')
                    return original(*args, **kwargs)

                view.side_effect = first_fails
                payload = b'' if body is None else json.dumps(body).encode('utf-8')
                headers = [f'{method} {route} HTTP/1.1', 'Host: 127.0.0.1', 'Connection: close',
                           'Authorization: Bearer ' + secret]
                if body is not None:
                    headers.extend(('Content-Type: application/json', 'Content-Length: %d' % len(payload)))
                if key is not None:
                    headers.append('Idempotency-Key: ' + key)
                with socket.create_connection(('127.0.0.1', self.port), timeout=15) as sock:
                    sock.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode('ascii') + payload)
                    with sock.makefile('rb') as stream:
                        wire = stream.read()
                self.assertEqual(1, wire.count(b'HTTP/1.1 '), wire)
                header_block, separator, reply_body = wire.partition(b'\r\n\r\n')
                self.assertTrue(separator, wire)
                status, *lines = header_block.decode('iso-8859-1').split('\r\n')
                self.assertEqual('HTTP/1.1 200 OK', status)
                answer = Response(200, [line.split(': ', 1) for line in lines], reply_body)
                self.assertEqual(1, view.call_count)
                self.assertNotIn(KEY_ENDS, answer.headers)
                self.assertEqual(len(reply_body), int(answer.headers['content-length']))
                self.assertIsNotNone(answer.data)
                return answer.data

        first = request('POST', path, {}, key='claim-transient-warning')
        self.assertEqual(agent, first['assignee'])
        self.assertEqual(first, request('POST', path, {}, key='claim-transient-warning'))
        request('GET', '/v1/projects')

    def test_failed_warning_is_null_in_next_and_wait(self):
        with mock.patch.object(self.service, 'agent_credential_expiry_view', side_effect=ValueError('unreadable')):
            for path in (ME + '/next', ME + '/wait'):
                with self.subTest(path=path):
                    answer = self.request('GET', path, token=self.key)
                    self.assertEqual(200, answer.status, answer.body)
                    self.assertIsNone(answer.data['credential_expiry'])
                    self.assertNotIn(KEY_ENDS, answer.headers)

    def test_sign_off_download_warns_the_calling_key(self):
        project = self.create_project(self.owner, 'Sign-off download')
        _, secret, made = self.agent_secret(self.owner, name='Sign-off agent', scopes=['read'], projects=[project])
        end = self.deadline(made['credential']['id'], 3)
        task = self.create_task(self.owner, project, 'Sign-off')
        self.assertEqual(201, task.status, task.data)
        markdown = '# Synthetic sign-off\n'
        with mock.patch.object(self.backend, 'standards_task_signoff', return_value={'markdown': markdown}):
            answer = self.request('GET', '/v1/projects/%s/tasks/%s/sign-off.md' % (project, task.data['id']),
                                  token=secret)
        self.assertEqual(200, answer.status, answer.body)
        self.assertEqual(markdown.encode('utf-8'), answer.body)
        self.assertEqual(end + '; level=urgent', answer.headers.get(KEY_ENDS))

    def test_keep_alive_clears_the_warning_before_early_refusals(self):
        self.deadline(self.credential, 3)
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        self.addCleanup(connection.close)

        def request(method, path, token=None, body=None):
            headers = {'Authorization': 'Bearer ' + token} if token else {}
            if body is not None:
                headers['Content-Type'] = 'application/json'
            connection.request(method, path, body, headers)
            reply = connection.getresponse()
            return Response(reply.status, reply.getheaders(), reply.read())

        first = request('GET', ME, self.key)
        self.assertEqual(200, first.status, first.data)
        self.assertIn(KEY_ENDS, first.headers)
        sock = connection.sock
        self.assertIsNotNone(sock)
        for method, path, token, body, status in (
                ('GET', '/v1/missing', None, None, 404),
                ('PATCH', ME, self.owner, '{', 422),
                ('GET', '/v1/sessions/current', self.owner, None, 200)):
            with self.subTest(path=path):
                reply = request(method, path, token, body)
                self.assertEqual(status, reply.status, reply.data)
                self.assertNotIn(KEY_ENDS, reply.headers)
                self.assertIs(connection.sock, sock)

    def test_my_work_warns_for_the_last_working_key_only(self):
        second = self.issue_second_key()
        self.deadline(self.credential, 2)
        self.deadline(second['id'], 15)

        def warnings():
            answer = self.request('GET', '/v1/me/work', token=self.owner)
            self.assertEqual(200, answer.status, answer.data)
            return [(row['credential_id'], row['expiry_warning'])
                    for row in answer.data['agent_credential_warnings']]

        self.assertEqual([], warnings())
        self.deadline(second['id'], 8)
        self.assertEqual([(second['id'], 'warning')], warnings())
        self.store.state['credentials'][second['id']]['suspended'] = {'reason': 'fixture'}
        self.assertEqual([(self.credential, 'urgent')], warnings())
        self.store.state['agents'][self.agent]['enabled'] = False
        self.assertEqual([], warnings())

    def test_my_work_prefers_ordinary_keys_and_falls_back_to_closed_scopes(self):
        second = self.issue_second_key()
        records = self.store.state['credentials']
        ordinary = records[self.credential]
        narrow = records[second['id']]
        self.deadline(self.credential, 2)

        def warnings():
            answer = self.request('GET', '/v1/me/work', token=self.owner)
            self.assertEqual(200, answer.status, answer.data)
            return [row['credential_id'] for row in answer.data['agent_credential_warnings']]

        for scope in ('nudges', 'verify', 'rooms', 'interview'):
            with self.subTest(scope=scope):
                narrow['scopes'] = [scope]
                self.deadline(second['id'], 30)
                self.assertEqual([self.credential], warnings())
                ordinary['suspended'] = {'reason': 'fixture'}
                self.assertEqual([], warnings())
                self.deadline(second['id'], 10)
                self.assertEqual([second['id']], warnings())
                del ordinary['suspended']

        narrow['scopes'] = ['read', 'nudges']
        self.assertEqual([second['id']], warnings())

    def test_http_client_prints_once_across_responses_and_preserves_stdout(self):
        end = self.deadline(self.credential, 3)
        who = self.request('GET', '/v1/sessions/current', token=self.key)
        original = http_client.Client

        class TwoReads(original):
            def whoami(self):
                super().whoami()
                return super().whoami()

        args = ['--base-url', 'http://127.0.0.1:%d' % self.port,
                '--token=' + self.key, 'whoami']
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(http_client, 'Client', TwoReads), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(0, http_client.main(args))
        self.assertEqual(json.dumps(who.data, indent=2) + '\n', stdout.getvalue())
        self.assertEqual(f'Agent sign-in ends at {end} (urgent).' + '\n', stderr.getvalue())

        self.deadline(self.credential, 15)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(0, http_client.main(args))
        self.assertEqual('', stderr.getvalue())

    def test_standalone_http_client_reads_a_warning(self):
        end = self.deadline(self.credential, 3)
        expected = self.request('GET', '/v1/sessions/current', token=self.key)
        standalone = self.tmp_path / 'http_client.py'
        shutil.copyfile(http_client.__file__, standalone)
        proc = subprocess.run([sys.executable, '-I', str(standalone), '--base-url',
                               'http://127.0.0.1:%d' % self.port, '--token=' + self.key, 'whoami'],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual(json.dumps(expected.data, indent=2) + '\n', proc.stdout)
        self.assertEqual('Agent sign-in ends at %s (urgent).\n' % end, proc.stderr)

    def test_client_keeps_stdout_and_exit_status_when_stderr_is_missing_or_unwritable(self):
        self.deadline(self.credential, 3)
        who = self.request('GET', '/v1/sessions/current', token=self.key)
        args = ['--base-url', 'http://127.0.0.1:%d' % self.port, '--token=' + self.key, 'whoami']
        broken_write, broken_flush = mock.Mock(), mock.Mock()
        broken_write.write.side_effect = OSError('synthetic stderr write failure')
        broken_flush.flush.side_effect = OSError('synthetic stderr flush failure')
        for stream in (None, broken_write, broken_flush):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stream):
                self.assertEqual(0, http_client.main(args))
            self.assertEqual(json.dumps(who.data, indent=2) + '\n', stdout.getvalue())

    @unittest.skipUnless(os.path.exists('/dev/full'), 'requires Linux /dev/full')
    def test_full_stderr_does_not_change_exit_status_at_shutdown(self):
        self.deadline(self.credential, 3)
        who = self.request('GET', '/v1/sessions/current', token=self.key)
        with open('/dev/full', 'wb') as full:
            proc = subprocess.run([sys.executable, http_client.__file__, '--base-url',
                                   'http://127.0.0.1:%d' % self.port, '--token=' + self.key, 'whoami'],
                                  stdout=subprocess.PIPE, stderr=full, text=True, timeout=30)
        self.assertEqual(0, proc.returncode)
        self.assertEqual(json.dumps(who.data, indent=2) + '\n', proc.stdout)

    def test_standalone_http_client_does_not_import_a_neighbouring_client_module(self):
        end = self.deadline(self.credential, 3)
        expected = self.request('GET', '/v1/sessions/current', token=self.key)
        standalone = self.tmp_path / 'http_client.py'
        shutil.copyfile(http_client.__file__, standalone)
        (self.tmp_path / 'client.py').write_text('raise SystemExit(37)\n', encoding='utf-8')
        proc = subprocess.run([sys.executable, '-E', str(standalone), '--base-url',
                               'http://127.0.0.1:%d' % self.port, '--token=' + self.key, 'whoami'],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual(json.dumps(expected.data, indent=2) + '\n', proc.stdout)
        self.assertEqual(f'Agent sign-in ends at {end} (urgent).' + '\n', proc.stderr)

    def test_client_rejects_trailing_header_data(self):
        valid = '2026-12-31T17:00:00Z; level=urgent'
        args = ['--base-url', 'http://127.0.0.1:%d' % self.port, '--token=' + self.key, 'whoami']
        for suffix in ('\x1b[31m', ' ', ', ' + valid):
            def whoami(client):
                client.on_key_ends(valid + suffix)
                return {'fixture': True}

            stdout, stderr = io.StringIO(), io.StringIO()
            with self.subTest(suffix=suffix), mock.patch.object(http_client.Client, 'whoami', whoami), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual(0, http_client.main(args))
                self.assertEqual({'fixture': True}, json.loads(stdout.getvalue()))
                self.assertEqual('', stderr.getvalue())

    def test_client_ignores_malformed_warning_headers(self):
        args = ['--base-url', 'http://127.0.0.1:%d' % self.port, '--token=' + self.key, 'whoami']

        def whoami(client):
            client.on_key_ends('tomorrow; level=urgent')
            client.on_key_ends('2026-12-31T17:00:00Z; level=unexpected')
            return {'fixture': True}

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(http_client.Client, 'whoami', whoami), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(0, http_client.main(args))
        self.assertEqual({'fixture': True}, json.loads(stdout.getvalue()))
        self.assertEqual('', stderr.getvalue())

    def test_sessions_workers_and_unusable_agent_keys_get_no_warning_header(self):
        self.deadline(self.credential, 3)
        person = self.request('GET', '/v1/sessions/current', token=self.owner)
        self.assertEqual(200, person.status, person.data)
        self.assertNotIn(KEY_ENDS, person.headers)
        project = self.create_project(self.owner, 'Sign-in warning project')
        issued = self.request('POST', '/v1/projects/%s/worker-credentials' % project,
                              {'actor': 'synthetic-warning-worker', 'scopes': ['read']}, token=self.owner)
        self.assertEqual(201, issued.status, issued.data)
        worker = issued.data['credential']
        self.store.state['credentials'][worker['id']]['expires_at'] = self.now + DAY
        answer = self.request('GET', '/v1/sessions/current', token=worker['secret'])
        self.assertEqual(200, answer.status, answer.data)
        self.assertNotIn(KEY_ENDS, answer.headers)
        agent = self.store.state['agents'][self.agent]
        record = self.store.state['credentials'][self.credential]
        for row, field, blocked in ((agent, 'enabled', False), (record, 'suspended', {'reason': 'fixture'}),
                                    (record, 'revoked', True)):
            with self.subTest(field=field):
                old = row.get(field)
                row[field] = blocked
                answer = self.request('GET', ME, token=self.key)
                self.assertIn(answer.status, (401, 403), answer.data)
                self.assertNotIn(KEY_ENDS, answer.headers)
                row[field] = old

    def test_damaged_policy_agents_list_with_no_agents_returns_null_and_logs(self):
        with self.store.lock:
            self.store.state['agents'].clear()
            self.store.state['credentials'].clear()
            self.store.state['credential_tokens'].clear()
            self.store.state['agent_credential_policy'] = {'schema_version': 1}
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            answer = self.request('GET', '/v1/agents?limit=10', token=self.owner)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([], answer.data['items'])
        self.assertIn('extend_all_expiring', answer.data)
        self.assertIsNone(answer.data['extend_all_expiring'])
        self.assertEqual(['Agent sign-in warnings unavailable.'], log.getvalue().splitlines())

    def test_my_work_isolates_a_broken_agent_key_from_healthy_warnings(self):
        broken_agent, _, broken_made = self.agent_secret(self.owner, name='Broken key agent', scopes=['read'])
        broken_cred = broken_made['credential']['id']
        self.deadline(self.credential, 2)
        self.deadline(broken_cred, 2)
        # An unhashable scope entry passes list() in credential_view and raises TypeError in last_working_agent_key.
        self.store.state['credentials'][broken_cred]['scopes'] = [{}]
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            work = self.request('GET', '/v1/me/work', token=self.owner)
        self.assertEqual(200, work.status, work.data)
        self.assertEqual([self.agent], [row['agent_id'] for row in work.data['agent_credential_warnings']])
        self.assertEqual(['Agent sign-in warnings unavailable.'], log.getvalue().splitlines())
        self.assertNotIn(broken_agent, [row['agent_id'] for row in work.data['agent_credential_warnings']])

    def test_any_kind_of_error_stays_with_its_agent_and_a_broken_clock_costs_only_the_warnings(self):
        broken_agent, _, broken_made = self.agent_secret(self.owner, name='Broken key agent', scopes=['read'])
        broken_cred = broken_made['credential']['id']
        self.deadline(self.credential, 2)
        self.deadline(broken_cred, 2)
        agents = self.service.list_agents(self.service.authenticate(self.owner))
        self.assertEqual({self.agent, broken_agent}, {agent['id'] for agent in agents})
        real = self.service.agent_credential_expiry_view

        def one_raises(key, **options):
            if key['id'] == broken_cred:
                raise RuntimeError('synthetic failure of one credential')
            return real(key, **options)

        log = io.StringIO()
        with contextlib.redirect_stderr(log), \
                mock.patch.object(self.service, 'agent_credential_expiry_view', side_effect=one_raises):
            warnings = self.service.agent_credential_warnings(agents)
        self.assertEqual([self.agent], [row['agent_id'] for row in warnings])
        self.assertEqual(['Agent sign-in warnings unavailable.'], log.getvalue().splitlines())

        self.service._warnings_failed = False
        log = io.StringIO()
        with contextlib.redirect_stderr(log), \
                mock.patch.object(self.service, '_request_expiry_moment', side_effect=RuntimeError('synthetic clock')):
            self.assertEqual([], self.service.agent_credential_warnings(agents))
        self.assertEqual(['Agent sign-in warnings unavailable.'], log.getvalue().splitlines())

    def test_my_work_damaged_policy_logs_once_across_multiple_agents(self):
        for name in ('Second ending agent', 'Third ending agent'):
            _, _, made = self.agent_secret(self.owner, name=name, scopes=['read'])
            self.deadline(made['credential']['id'], 2)
        self.deadline(self.credential, 2)
        agents = self.service.list_agents(self.service.authenticate(self.owner))
        self.assertEqual(3, len(agents))
        self.damage_policy()
        log = io.StringIO()
        with contextlib.redirect_stderr(log), \
                mock.patch.object(self.service, 'warning_health', wraps=self.service.warning_health) as health:
            warnings = self.service.agent_credential_warnings(agents)
        self.assertEqual([], warnings)
        self.assertEqual(1, health.call_count)
        self.assertEqual(['Agent sign-in warnings unavailable.'], log.getvalue().splitlines())

    def test_unwritable_warning_log_keeps_responses_and_warnings(self):
        self.deadline(self.credential, 2)
        self.damage_policy()
        broken_write = mock.Mock()
        broken_write.write.side_effect = OSError('synthetic stderr write failure')
        for stream in (broken_write, None):
            self.service._warnings_failed = False
            with contextlib.redirect_stderr(stream):
                damaged = self.request('GET', ME, token=self.key)
                self.assertEqual(200, damaged.status, damaged.data)
                self.assertNotIn(KEY_ENDS, damaged.headers)
        with self.store.lock:
            del self.store.state['agent_credential_policy']
        with contextlib.redirect_stderr(broken_write):
            restored = self.request('GET', ME, token=self.key)
        self.assertEqual(200, restored.status, restored.data)
        self.assertIn(KEY_ENDS, restored.headers)

    def test_blocking_warning_log_does_not_hold_up_a_second_warning(self):
        self.deadline(self.credential, 2)
        entered = threading.Event()
        release = threading.Event()

        class BlockingStderr:
            def __init__(self):
                self.lines = []

            def write(self, text):
                self.lines.append(text)
                if 'unavailable' in text:
                    entered.set()
                    release.wait(timeout=5)
                return len(text)

            def flush(self):
                pass

        stream = BlockingStderr()
        first_done = threading.Event()

        def trigger_first():
            self.service.warning_health(True)
            first_done.set()

        with contextlib.redirect_stderr(stream):
            first = threading.Thread(target=trigger_first, daemon=True)
            first.start()
            try:
                self.assertTrue(entered.wait(timeout=5), 'first warning log did not start writing')
                acquired = self.service._warning_lock.acquire(blocking=False)
                if acquired:
                    self.service._warning_lock.release()
                self.assertTrue(acquired, 'warning_lock was still held while writing to stderr')
                second_result = {}

                def run_second():
                    second_result['answer'] = self.request('GET', ME, token=self.key)

                second = threading.Thread(target=run_second, daemon=True)
                second.start()
                second.join(timeout=2)
                self.assertFalse(second.is_alive(), 'second warning was held up by the blocked log')
                self.assertEqual(200, second_result['answer'].status, second_result['answer'].data)
                self.assertIn(KEY_ENDS, second_result['answer'].headers)
            finally:
                release.set()
                first.join(timeout=5)
        self.assertTrue(first_done.is_set())

    def test_expiry_line_shows_unknown_expiry_for_unreadable_dates(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        kit = Path(__file__).resolve().parents[1]
        script = (
            "const [shim, lib] = process.argv.slice(1);"
            "await import(shim);"
            "const { expiryLine } = await import(lib);"
            "const cases = ["
            "  ['working', { id: 'c1', working: true, revoked: false }],"
            "  ['expired', { id: 'c2', working: false, revoked: false }],"
            "  ['suspended', { id: 'c3', working: false, revoked: false, suspended: { at: 'x', reason: 'y' } }],"
            "  ['revoked', { id: 'c4', working: false, revoked: true }],"
            "];"
            "const badValues = [null, undefined, '', 'not-a-date', false, 0];"
            "const out = { bad: [], good: {} };"
            "for (const [kind, base] of cases) {"
            "  for (const val of badValues) {"
            "    const text = expiryLine({ ...base, expires_at: val }).textContent;"
            "    out.bad.push({ kind, val: val === undefined ? 'undefined' : val, text });"
            "  }"
            "  const goodEl = expiryLine({ ...base, expires_at: '2026-12-01T00:00:00Z' });"
            "  out.good[kind] = { text: goodEl.textContent, timeCount: goodEl.all((e) => e.tagName === 'TIME').length };"
            "}"
            "console.log(JSON.stringify(out));"
        )
        done = subprocess.run([node, '--input-type=module', '-e', script,
                               (kit / 'tests' / 'web_dom_shim.mjs').as_uri(),
                               (kit / 'web' / 'js' / 'credentialLifetime.js').as_uri()],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        result = json.loads(done.stdout.strip())
        prefixes = {'working': 'Unknown expiry', 'expired': 'Expired', 'suspended': 'Suspended', 'revoked': 'Revoked'}
        for item in result['bad']:
            with self.subTest(kind=item['kind'], val=item['val']):
                self.assertIn('Unknown expiry', item['text'])
                self.assertTrue(item['text'].startswith(prefixes[item['kind']]), item['text'])
                self.assertNotIn('1969', item['text'])
                self.assertNotIn('1970', item['text'])
                self.assertNotIn('not-a-date', item['text'])
        for kind, expected_prefix in (('working', 'Expires '), ('expired', 'Expired; expiry '),
                                      ('suspended', 'Suspended until an operator confirms it; expiry '),
                                      ('revoked', 'Revoked; expiry ')):
            with self.subTest(good=kind):
                self.assertTrue(result['good'][kind]['text'].startswith(expected_prefix), result['good'][kind]['text'])
                self.assertNotIn('Unknown expiry', result['good'][kind]['text'])
                self.assertEqual(1, result['good'][kind]['timeCount'])



if __name__ == '__main__':
    unittest.main()
